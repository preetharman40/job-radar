#!/usr/bin/env python3
"""
test_pure.py - unit tests for the pure functions, as a refactoring safety net.

    python3 test_pure.py            # or: python3 -m unittest test_pure -v

selftest.py proves the lanes RUN. This proves they still DECIDE the same way,
which is a different question and the one that matters when moving code. A
sweep that completes happily while classify_location has started reading
"Americana, Los Angeles" as American is a worse failure than a crash, because
nothing reports it.

Every expectation here was produced by RUNNING the function and reading the
result, never by reasoning about what it ought to return. That is not
pedantry: two expectations written the other way round on 2026-10-27 were
wrong, and "Remote (United States / Canada)" returns CA rather than CA-OPTION,
which is not what you would guess from the name.

Most cases are regressions for bugs the comments in the source record as
having actually happened. They are the highest-value tests in the file,
because each one has already cost somebody a day.

Standard library only - unittest, no pytest.
"""
import contextlib
import glob
import gzip
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import adapters                                                    # noqa: E402
import fetchcore as fc                                             # noqa: E402
import floorcheck as fcheck                                        # noqa: E402
import job_radar as jr                                             # noqa: E402
import logq                                                        # noqa: E402
import notify_send as ns                                           # noqa: E402
import reads                                                       # noqa: E402
import reposts                                                     # noqa: E402

# title_match consults VENDORS, which main() normally fills from targets.json.
# Without this the vendor family never matches and a third of the title rules
# are silently untested.
jr.VENDORS.update(x.lower() for x in
                  json.load(open(jr.TARGETS)).get("devops_vendors", []))


def _mod(name, path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, path))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class TestClassifyLocation(unittest.TestCase):
    """Geography is the filter that decides what you never see, so a wrong
    bucket is invisible by construction - the posting simply is not there."""

    CASES = [
        # (location, bucket, kept)
        ("Toronto, ON",                        "CA",        True),
        ("Mississauga, Ontario, Canada",       "CA",        True),
        ("Hamilton, ON",                       "CA",        True),
        ("London, ON",                         "CA",        True),
        ("Remote, Canada",                     "CA",        True),
        # Both halves of a dual posting count as reachable.
        ("Remote (United States / Canada)",    "CA",        True),
        ("2 Locations",                        "MULTI",     True),
        ("Worldwide",                          "GLOBAL",    True),
        ("Home based - Worldwide",             "GLOBAL",    True),
        # The bare-Americas rule, added 2026-10-27: 74 postings were being
        # dropped as OTHER.
        ("Home Based - Americas",              "NA-REMOTE", True),
        ("Americas",                           "NA-REMOTE", True),
        ("North & South America",              "NA-REMOTE", True),
        # ...and the veto that keeps LATAM out of it.
        ("Latin America - Remote",             "OTHER",     False),
        ("LATAM - Remote",                     "OTHER",     False),
        # "Americana" is a Brazilian city AND a Los Angeles mall, and both
        # appear in real location fields. Matching "america" as a substring
        # claimed them; the rule is plural-only for exactly this reason.
        ("Americana, Los Angeles",             "OTHER",     False),
        ("Americana, Glendale",                "OTHER",     False),
        # Ambiguous city names need a province or "canada" beside them.
        # "Burlington, MA" and "Melbourne, Victoria" were both read as
        # Canadian before CA_CITIES_AMBIGUOUS existed.
        ("Burlington, MA",                     "OTHER",     False),
        ("Melbourne, Victoria, Australia",     "OTHER",     False),
        ("Hamilton, Bermuda",                  "OTHER",     False),
        ("London, UK",                         "OTHER",     False),
        ("Remote - US",                        "US-ONLY",   False),
        ("United States of America",           "US-ONLY",   False),
        ("Bangalore, India",                   "OTHER",     False),
        ("Dublin, Ireland",                    "OTHER",     False),
        # A bare "Remote" is NOT global. Airbnb's own postings say
        # "US - Remote Eligible ... a state where Airbnb has an entity".
        ("Remote",                             "OTHER",     False),
        ("",                                   "OTHER",     False),
    ]

    def test_buckets(self):
        for loc, bucket, keep in self.CASES:
            with self.subTest(loc=loc):
                self.assertEqual(jr.classify_location(loc), (bucket, keep))

    def test_substring_matching_never_returns(self):
        """'amer' inside 'United States of America' and 'milton' inside
        'Hamilton' each caused a wrong bucket once. Word boundaries only."""
        self.assertEqual(jr.classify_location("Hamilton, Bermuda")[0], "OTHER")
        self.assertNotEqual(jr.classify_location("Milton, ON")[0], "OTHER")


class TestTitleMatch(unittest.TestCase):
    """A tier-0 title is invisible, not merely ranked low - it never reaches
    score() at all. Recall bugs here cost whole categories of job."""

    MATCH = [
        ("DevOps Engineer", 4), ("Site Reliability Engineer", 4),
        ("Cloud Engineer", 4), ("Senior DevOps Engineer", 4),
        # Added 2026-10-27; all were tier 0 and therefore invisible.
        ("DevSecOps Engineer", 4),
        ("Dev Ops II, Public Cloud", 4),
        ("Kubernetes (K8S) / HPC Engineer", 4),
        ("Platform Administration Lead with Management Experience", 4),
        ("VMware Cloud Foundation (VCF) Operations Engineer", 3),
    ]
    # Must stay out. The first is the whole reason the platform rule carries a
    # (?<!power ) lookbehind; it arrived in the same week as the ones above.
    NO_MATCH = ["Power BI & Power Platform Administrator",
                "Specialist Systems, IT", "Second Cook",
                "Structural Engineer-in-Training"]

    def test_matches(self):
        for title, tier in self.MATCH:
            with self.subTest(title=title):
                self.assertEqual(jr.title_match(title, "x")[0], tier)

    def test_non_matches(self):
        for title in self.NO_MATCH:
            with self.subTest(title=title):
                self.assertEqual(jr.title_match(title, "x"), (0, None))

    def test_adding_a_rule_can_only_raise_a_tier(self):
        """title_match returns the BEST tier among all matching rules, which
        is what makes new rules safe to add: nothing can lose its tier."""
        self.assertGreaterEqual(jr.title_match("DevOps Engineer", "x")[0],
                                jr.title_match("Cloud Operations", "x")[0])

    # The separator between "cloud" and "ops" is optional, because boards
    # spell the job all four ways and the rule used to require a space.
    # Found 2026-12-02 on smartrecruiters/LGIHealthcareSolutionsSanteInc,
    # whose "CloudOps Expert" scored 0 on a board the radar had just added -
    # the same class of gap the devops rule already handles with dev[\s-]?ops.
    # Measured over 12,808 fast-lane titles, the widening admits 0 extra, so
    # it costs nothing; these tests are what stop the space creeping back in.
    CLOUD_OPS_SPELLINGS = ("CloudOps Expert", "Cloud Ops Engineer",
                           "Cloud-Ops Specialist", "Cloud Operations Engineer",
                           "Cloud Operations Engineer II")

    def test_every_spelling_of_cloud_ops_scores_the_same(self):
        for title in self.CLOUD_OPS_SPELLINGS:
            with self.subTest(title=title):
                tier, family = jr.title_match(title, "x")
                self.assertEqual((tier, family), (3, "devops"))

    # The boundary is what keeps the widening free. Without \bcloud the first
    # of these matches inside "iCloud", and without the (operations|ops)
    # alternation the rest match on any word starting "op".
    CLOUD_OPS_NON_MATCHES = ("iCloud Operations", "Cloud Optimization Lead",
                             "Cloudy Ops", "Cloud Opportunity Manager")

    def test_the_widened_cloud_rule_still_refuses_near_misses(self):
        for title in self.CLOUD_OPS_NON_MATCHES:
            with self.subTest(title=title):
                self.assertEqual(jr.title_match(title, "x"), (0, None))

    def test_the_vendor_gap_form_survived_the_widening(self):
        """The rule has two halves and only the first was changed; the
        second is what rescues a product name sitting between the words."""
        self.assertEqual(
            jr.title_match("VMware Cloud Foundation (VCF) Operations Engineer",
                           "x"), (3, "devops"))


class TestLevelOf(unittest.TestCase):
    CASES = [("DevOps Engineer", "mid"), ("Senior DevOps Engineer", "senior"),
             ("Sr. DevOps Engineer", "senior"), ("DevOps Engineer III", "senior"),
             ("Junior DevOps Engineer", "entry"), ("DevOps Intern", "intern"),
             ("Director of Engineering", "exec"), ("DevSecOps, Lead", "exec"),
             # "Senior Associate" is a grade BELOW senior at the consultancies
             # that use it, so it is deliberately read as mid.
             ("Senior Associate Engineer", "mid")]

    def test_levels(self):
        for title, lvl in self.CASES:
            with self.subTest(title=title):
                self.assertEqual(jr.level_of(title), lvl)


class TestScore(unittest.TestCase):
    def test_aliases_score_once(self):
        """'Kubernetes (K8s)' used to score the one skill twice. 45 of 177
        rows were inflated by 1-2 points before groups were deduped."""
        many = jr.score("DevOps Engineer", "x", 4, "devops",
                        "kubernetes k8s kubectl eks aks openshift")[0]
        one = jr.score("DevOps Engineer", "x", 4, "devops", "kubernetes")[0]
        self.assertEqual(many, one)

    def test_canonical_name_is_reported_not_the_synonym(self):
        _s, kw, _l = jr.score("DevOps Engineer", "x", 4, "devops", "k8s and terragrunt")
        self.assertIn("kubernetes", kw)
        self.assertIn("terraform", kw)

    def test_level_moves_the_score_in_the_right_direction(self):
        blob = "kubernetes terraform aws docker"
        entry = jr.score("Junior DevOps Engineer", "x", 4, "devops", blob)[0]
        mid = jr.score("DevOps Engineer", "x", 4, "devops", blob)[0]
        senior = jr.score("Senior DevOps Engineer", "x", 4, "devops", blob)[0]
        execu = jr.score("Director of DevOps", "x", 4, "devops", blob)[0]
        self.assertGreater(entry, mid)
        self.assertGreater(mid, senior)
        self.assertGreater(senior, execu)

    def test_empty_blob_does_not_crash(self):
        for blob in ("", None):
            with self.subTest(blob=blob):
                s, kw, _ = jr.score("DevOps Engineer", "x", 4, "devops", blob)
                self.assertEqual(kw, [])
                self.assertIsInstance(s, int)

    def test_kw_list_is_capped_and_ordered_by_weight(self):
        blob = " ".join(f[0] for f in jr.SKILL_GROUPS)
        _s, kw, _l = jr.score("DevOps Engineer", "x", 4, "devops", blob)
        self.assertLessEqual(len(kw), 10)
        weights = {c: w for c, w, _ in jr.SKILL_GROUPS}
        self.assertEqual(weights[kw[0]], max(weights[k] for k in kw))


class TestDiscoverHelpers(unittest.TestCase):
    dc = None

    @classmethod
    def setUpClass(cls):
        cls.dc = _mod("dc", "discover.py")

    def test_legal_suffix_is_stripped(self):
        """LinkedIn renders the employer as registered - 'Tecsys Inc.' - so
        every variant was tecsysinc and the real board, tecsys, was unreachable."""
        self.assertIn("tecsys", self.dc.variants("Tecsys Inc."))
        self.assertIn("interac", self.dc.variants("Interac Corp."))

    def test_descriptive_words_are_NOT_stripped(self):
        """Taking 'Solutions' off 'Enterprise Solutions Inc' would probe
        'enterprise' - a live Recruitee DEMO account that answers 200 with
        sample postings. Five boards were added that way once."""
        self.assertNotIn("enterprise", self.dc.variants("Enterprise Solutions Inc"))

    def test_tier2_is_a_superset_of_tier1(self):
        for n in ("Foo Inc", "MaintainX", "Smile Digital Health"):
            with self.subTest(n=n):
                self.assertTrue(set(self.dc.variants(n))
                                <= set(self.dc.variants(n, 2)))

    def test_title_overlap_matches_by_containment(self):
        mt, _bt = self.dc.title_overlap(
            ["Cloud Engineer"], ["Cloud Engineer, Automation (Remote Ontario)"])
        self.assertEqual(mt, "Cloud Engineer")

    def test_title_overlap_rejects_short_strings(self):
        """An 8-character floor, or 'SRE' matches half the internet."""
        self.assertEqual(self.dc.title_overlap(["SRE"], ["Site Reliability Engineer"]),
                         (None, None))

    def test_title_overlap_rejects_the_known_impostor(self):
        """greenhouse/nasdaq answers 200 with an AVP and a sysadmin, and
        nothing resembling the DevOps Cloud Engineer that was mailed."""
        self.assertEqual(
            self.dc.title_overlap(["DevOps Cloud Engineer"],
                                  ["AVP - Product Strategy",
                                   "Specialist - Systems and Network Administration"]),
            (None, None))


class TestInboxParsing(unittest.TestCase):
    ib = None

    @classmethod
    def setUpClass(cls):
        cls.ib = _mod("ib", "inbox.py")

    def test_alt_company_skips_chrome(self):
        frag = ('<img alt="LinkedIn"><img alt="Messaging icon">'
                '<img alt="ElevenLabs">')
        self.assertEqual(self.ib._alt_company(frag), "ElevenLabs")

    def test_alt_company_unescapes(self):
        self.assertEqual(self.ib._alt_company('<img alt="K&amp;K Global">'),
                         "K&K Global")

    def test_title_anchor_must_point_at_this_job(self):
        """The account footer falls inside the last segment, and every one of
        its links is a plausible title. Blocklisting them by name fixed six
        rows and mis-titled eight more as 'Help'; matching on the href cannot
        be outrun that way."""
        frag = ('<a href="https://www.linkedin.com/jobs/view/123">Infrastructure Engineer</a>'
                '<a href="https://www.linkedin.com/help">Help</a>'
                '<a href="https://www.linkedin.com/settings">Manage recommendations</a>')
        self.assertEqual(self.ib._title_from(frag, "123"), "Infrastructure Engineer")

    def test_li_segments_groups_by_job_id(self):
        # Absolute URLs: LI_VIEW anchors on the linkedin.com host, so a
        # relative href is not a posting link. (This test failed first time
        # because the FIXTURE was wrong, not the parser - worth keeping the
        # real shape rather than a convenient one.)
        base = "https://www.linkedin.com"
        html = (f'<a href="{base}/jobs/view/111"></a>'
                f'<a href="{base}/jobs/view/111">A</a>'
                f'<a href="{base}/comm/jobs/view/222"></a>'
                f'<a href="{base}/comm/jobs/view/222">B</a>')
        segs = self.ib.li_segments(html)
        self.assertEqual([s[0] for s in segs], ["111", "222"])

    def test_clean_loc_prefers_a_province_code(self):
        """A province code is an unambiguous end-of-location marker; a list of
        badge names never will be, because the next redesign adds one more."""
        self.assertEqual(
            self.ib._clean_loc("Toronto, ON Actively recruiting 13 school alumni"),
            "Toronto, ON")

    def test_employer_skiplist(self):
        for name in ("LinkedIn", "Jobgether", "Indeed"):
            with self.subTest(name=name):
                self.assertTrue(self.ib.EMP_SKIP.match(name))
        self.assertFalse(self.ib.EMP_SKIP.match("Shopify"))


class TestInboxDedupe(unittest.TestCase):
    """The alert-mail dedupe. No network, no IMAP.

    Every one of these is a real row from the 2026-10-27 run that either
    buzzed the phone when it should not have, or would have been lost if the
    noise filtering had been done by removing rows instead of labelling them.
    """

    ib = None

    @classmethod
    def setUpClass(cls):
        cls.ib = _mod("ib2", "inbox.py")

    # ---- company matching -------------------------------------------------
    def _same(self, a, b):
        return self.ib._same_employer(self.ib._co_tokens(a),
                                      self.ib._co_tokens(b))

    def test_the_mail_and_the_board_spell_an_employer_differently(self):
        """`seen` held "Associate, DevOps Engineer" at BMO; the mail said BMO
        Capital Markets. Exact normalising made that a near-miss, so the one
        real duplicate of the night went to the phone."""
        self.assertTrue(self._same("BMO Capital Markets", "BMO"))
        self.assertTrue(self._same("The Nationwide Group", "Nationwide"))
        self.assertTrue(self._same("Tecsys Inc.", "Tecsys"))

    def test_a_shared_word_is_not_a_shared_employer(self):
        """Canada Life is not Sun Life. An earlier draft stripped "canada" as
        a generic word and merged the two insurers."""
        self.assertFalse(self._same("Canada Life", "Sun Life"))
        self.assertFalse(self._same("Telus Health", "telus-digital"))
        self.assertFalse(self._same("Keyfactor", "Scotiabank"))

    def test_substring_matching_is_not_used(self):
        """"interac" sits inside "guesttekinteractiveentertainment", so raw
        containment would have dropped a real GuestTek posting as a duplicate
        of an Interac one."""
        self.assertFalse(
            self._same("GuestTek Interactive Entertainment Ltd", "Interac"))

    def test_an_unnameable_company_falls_back_to_equality(self):
        for a, b, want in (("", "", True), ("", "BMO", False),
                           ("Ltd", "Inc", False)):
            with self.subTest(a=a, b=b):
                self.assertEqual(self._same(a, b), want)

    # ---- url normalising --------------------------------------------------
    def test_url_compares_the_way_the_tracker_stores_it(self):
        for raw, want in (
                ("https://www.linkedin.com/jobs/view/4477455763",
                 "https://www.linkedin.com/jobs/view/4477455763"),
                ("https://www.linkedin.com/jobs/view/4477455763?refId=x",
                 "https://www.linkedin.com/jobs/view/4477455763"),
                ("https://www.linkedin.com/jobs/view/4477455763).",
                 "https://www.linkedin.com/jobs/view/4477455763")):
            with self.subTest(raw=raw):
                self.assertEqual(self.ib._clean_url(raw), want)

    # ---- recommendation blocks -------------------------------------------
    def _msg(self, *ids, heading="similar jobs you may be interested in"):
        parts = []
        for n, jid in enumerate(ids):
            if heading and n == 1:
                parts.append(f"<h3>{heading}</h3>")
            parts.append(f'<a href="https://www.linkedin.com/jobs/view/{jid}">'
                         f'job {jid}</a>')
        return "".join(parts)

    def test_jobs_under_a_suggestion_heading_are_identified(self):
        got = self.ib._reco_ids(self._msg("111", "222", "333"))
        self.assertEqual(got, {"222", "333"})

    def test_a_heading_before_any_job_relabels_nothing(self):
        """A digest whose own header matches must not have every row
        relabelled - and, when this filtering removed rows rather than
        labelling them, must not be emptied."""
        html = ('<h3>similar jobs you may be interested in</h3>'
                '<a href="https://www.linkedin.com/jobs/view/111">a</a>')
        self.assertEqual(self.ib._reco_ids(html), set())

    def test_no_heading_means_nothing_is_a_suggestion(self):
        self.assertEqual(self.ib._reco_ids(self._msg("111", "222",
                                                     heading=None)), set())
        self.assertEqual(self.ib._reco_ids(""), set())
        self.assertEqual(self.ib._reco_ids(None), set())

    def test_a_job_above_and_below_the_heading_is_not_a_suggestion(self):
        """LinkedIn repeats a job inside its own suggestion block. If it
        arrived as a real alert row too, that is what it is."""
        html = (self._msg("111", "222") +
                '<a href="https://www.linkedin.com/jobs/view/111">again</a>')
        self.assertNotIn("111", self.ib._reco_ids(html))

    # ---- already applied --------------------------------------------------
    def test_the_applied_marker_needs_its_date(self):
        """LinkedIn's confirmation mail says "Applied on October 28, 2026" on
        the job you just applied to. A bare "Applied" is not enough - it shows
        up in prose - and dropping a real posting is the worse error."""
        self.assertTrue(self.ib.LI_APPLIED.search("Applied on October 28, 2026"))
        self.assertFalse(self.ib.LI_APPLIED.search("Applied Sciences"))
        self.assertFalse(self.ib.LI_APPLIED.search("applied research methods"))
        self.assertFalse(self.ib.LI_APPLIED.search("Applied"))


class TestInboxExpiry(unittest.TestCase):
    """Turning an unverifiable mailed link into a checkable one. No network.

    verify_tracked SKIPS linkedin.com by design, so a row tracked under a
    mailed link can never be found closed. Where the employer pass proved the
    employer's own board carries the mailed title, that posting's URL is the
    same req on a host the expiry check can read.
    """

    ib = None

    @classmethod
    def setUpClass(cls):
        cls.ib = _mod("ib6", "inbox.py")
        cls.vt = _mod("vt6", "verify_tracked.py")

    VERIFIED = {"verdict": "verified", "platform": "greenhouse",
                "token": "capco", "mail_title": "DevOps Engineer",
                "apply_url": "https://job-boards.greenhouse.io/capco/jobs/7765458"}

    def test_the_mailed_host_is_unverifiable_and_the_ats_host_is_not(self):
        """The whole reason for the swap, asserted against the real skip list."""
        self.assertTrue(self.vt.skipped(
            "https://www.linkedin.com/jobs/view/4477455763"))
        self.assertFalse(self.vt.skipped(self.VERIFIED["apply_url"]))

    def test_a_verified_board_supplies_the_apply_url(self):
        self.assertEqual(self.ib.ats_apply_url(self.VERIFIED, "DevOps Engineer"),
                         self.VERIFIED["apply_url"])

    def test_only_for_the_title_the_match_was_made_on(self):
        """An employer turns up in one week's mail under several titles, and
        the cached URL belongs to whichever one matched. Pointing an
        application at the wrong req is worse than keeping the mailed link."""
        self.assertIsNone(
            self.ib.ats_apply_url(self.VERIFIED, "Site Reliability Engineer"))

    def test_title_spelling_differences_still_match(self):
        for t in ("devops engineer", "DevOps  Engineer", "Dev-Ops Engineer"):
            with self.subTest(t=t):
                self.assertEqual(self.ib.ats_apply_url(self.VERIFIED, t),
                                 self.VERIFIED["apply_url"])

    def test_an_unverified_board_supplies_nothing(self):
        """"Live board, mailed title absent" means closed OR a lookalike and
        cannot tell which: of the 9 unverified employers cached on 2026-10-28,
        recruitee/accenture and recruitee/synechron are Recruitee DEMO
        accounts and greenhouse/nasdaq is a different entity. It must never
        produce a URL, and it must never withhold a row."""
        for verdict in ("unverified", "dead", "no-target-roles", "already"):
            with self.subTest(verdict=verdict):
                info = {**self.VERIFIED, "verdict": verdict}
                self.assertIsNone(self.ib.ats_apply_url(info, "DevOps Engineer"))

    def test_missing_pieces_never_raise(self):
        for info in (None, {}, {"verdict": "verified"},
                     {"verdict": "verified", "mail_title": "DevOps Engineer"},
                     {"verdict": "verified", "apply_url": "https://x/1"}):
            with self.subTest(info=info):
                self.assertIsNone(self.ib.ats_apply_url(info, "DevOps Engineer"))

    def test_the_employer_cache_adds_its_column_once(self):
        """The cache predates apply_url, so the column is ALTERed in. Re-running
        must not raise - employer_cache is called on every run."""
        import sqlite3 as sq
        with tempfile.TemporaryDirectory() as d:
            c = sq.connect(os.path.join(d, "t.sqlite3"))
            # the pre-apply_url schema, exactly as it was on disk
            c.execute("CREATE TABLE employer_board("
                      "name TEXT PRIMARY KEY, at TEXT, verdict TEXT, "
                      "platform TEXT, token TEXT, postings INTEGER, "
                      "evidence TEXT)")
            c.execute("INSERT INTO employer_board VALUES"
                      "('Capco','now','verified','greenhouse','capco',707,'a -> b')")
            c.commit()
            for _ in range(3):
                self.ib.employer_cache(c)
            cols = [r[1] for r in c.execute("PRAGMA table_info(employer_board)")]
            self.assertIn("apply_url", cols)
            # the existing row survived, carrying NULL
            self.assertEqual(
                list(c.execute("SELECT name, apply_url FROM employer_board")),
                [("Capco", None)])

    def test_report_employers_returns_the_report_and_the_data(self):
        """Its return shape is a contract now - main() unpacks two values."""
        with tempfile.TemporaryDirectory() as d:
            tg = os.path.join(d, "targets.json")
            with open(tg, "w") as fh:
                json.dump({"greenhouse": [], "devops_vendors": []}, fh)
            got = self.ib.report_employers({}, tg, conn=None)
        self.assertIsInstance(got, tuple)
        self.assertEqual(len(got), 2)
        self.assertIsInstance(got[0], str)
        self.assertIsInstance(got[1], dict)


class TestAggregatorAgeing(unittest.TestCase):
    """Calling an unfetchable row stale on the only evidence there is.

    A linkedin.com posting cannot be fetched (verify_tracked.SKIP_HOSTS), so
    the date it entered the tracker is all there is to go on. These assert the
    threshold and its boundary, because nothing in the tracker is currently
    old enough to exercise it in production - the oldest LinkedIn row on
    2026-10-28 was 5 days old, so the path would otherwise go untested until
    it fired on live data.
    """

    vt = None
    NOW = datetime(2026, 10, 28, 12, 0, tzinfo=timezone.utc)

    @classmethod
    def setUpClass(cls):
        cls.vt = _mod("vt7", "verify_tracked.py")

    def test_the_threshold_is_ten_days(self):
        """Dropped from 45 on request: "24 hours old is acceptable, but a week
        old" is the standard, and 45 days never fired once."""
        self.assertEqual(self.vt.AGGREGATOR_STALE_DAYS, 10)

    def test_the_cutoff_is_that_many_days_back(self):
        self.assertEqual(self.vt.aggregator_cutoff(self.NOW, 10), "2026-10-18")
        self.assertEqual(self.vt.aggregator_cutoff(self.NOW, 45), "2026-09-13")
        self.assertEqual(self.vt.aggregator_cutoff(self.NOW), "2026-10-18")

    def test_a_row_is_stale_only_once_it_is_past_the_threshold(self):
        """Strictly before the cutoff, so exactly ten days old is not yet
        stale. Checked either side of the boundary, not just in the middle."""
        cases = {"2026-10-16": True,    # 12 days - stale
                 "2026-10-17": True,    # 11 days - stale
                 "2026-10-18": False,   # exactly 10 - not yet
                 "2026-10-19": False,   # 9 days
                 "2026-10-27": False}   # yesterday
        for day, want in cases.items():
            with self.subTest(found=day):
                url = "https://www.linkedin.com/jobs/view/1"
                got = self.vt.stale_rows({url: day}, [url], self.NOW)
                self.assertEqual(bool(got), want)

    def test_the_tuple_matches_the_tracked_live_shape(self):
        """Five columns, inserted straight into tracked_live."""
        url = "https://www.linkedin.com/jobs/view/1"
        row, = self.vt.stale_rows({url: "2026-10-01"}, [url], self.NOW)
        self.assertEqual(len(row), 5)
        self.assertEqual(row[0], url)
        self.assertEqual(row[1], "stale")
        self.assertEqual(row[2], 0)
        self.assertTrue(row[3].startswith("2026-10-28T"))
        self.assertIn("found 2026-10-01", row[4])

    def test_a_row_with_no_found_date_is_left_alone(self):
        """The date is the only evidence; no evidence is not evidence of
        staleness. A row with no `Found:` line must not be labelled."""
        url = "https://www.linkedin.com/jobs/view/1"
        self.assertEqual(self.vt.stale_rows({}, [url], self.NOW), [])
        self.assertEqual(self.vt.stale_rows({url: ""}, [url], self.NOW), [])

    def test_only_unfetchable_rows_are_considered(self):
        """An old row on a real ATS host is checked by fetching it, not aged -
        passing it here would label a job we can actually verify."""
        ats = "https://job-boards.greenhouse.io/capco/jobs/7765458"
        self.assertEqual(
            self.vt.stale_rows({ats: "2026-01-01"}, [], self.NOW), [])
        self.assertTrue(self.vt.skipped("https://www.linkedin.com/jobs/view/1"))
        self.assertFalse(self.vt.skipped(ats))

    def test_stale_is_never_the_state_the_purge_deletes_on(self):
        """purge_expired.py deletes on `expired`/gone. If ageing ever started
        writing that state, lowering the threshold would start destroying
        application records instead of labelling them."""
        url = "https://www.linkedin.com/jobs/view/1"
        row, = self.vt.stale_rows({url: "2026-01-01"}, [url], self.NOW)
        self.assertEqual(row[1], "stale")
        self.assertNotEqual(row[1], "gone")


class TestRatecheck(unittest.TestCase):
    rc = None

    @classmethod
    def setUpClass(cls):
        cls.rc = _mod("rc", "ratecheck.py")

    def test_http_429_pattern_ignores_digits_in_urls(self):
        """`"429" in line` counted 6 non-errors out of 714 - sweep summaries
        whose scanned count contained those digits, and two job URLs."""
        self.assertTrue(self.rc.HTTP_429.search(
            "- workday/TC Energy: HTTPError HTTP Error 429: Too Many Requests"))
        self.assertFalse(self.rc.HTTP_429.search(
            "- https://jobs.canadalife.com/job/Toronto-x/1451429733/"))
        self.assertFalse(self.rc.HTTP_429.search(
            "_0 shown · 143 matched · 56429 scanned · 1126 boards"))

    def test_board_name_may_contain_spaces(self):
        """`- (\\S+):` could not match 'workday/TC Energy:', so the worst
        offender - 116 errors - never appeared in the report at all."""
        m = self.rc.BOARD_RE.match(
            "  - workday/TC Energy: HTTPError HTTP Error 429: Too Many Requests")
        self.assertEqual(m.group(1).strip(), "workday/TC Energy")

    def test_run_of_reads_all_three_log_shapes(self):
        """One run per lane, and the three lanes write three shapes. fast.log
        has no header at all - its stamp is a prefix on every line."""
        self.assertEqual(
            self.rc._run_of("# Job Radar - NEW SINCE LAST RUN - "
                            "2026-10-28T18:12Z"),
            (("2026-10-28", "18:12"), ""))
        self.assertEqual(
            self.rc._run_of("=== 2026-10-28T19:13Z refreshing fast.json ==="),
            (("2026-10-28", "19:13"), " refreshing fast.json ==="))
        stamp, rest = self.rc._run_of(
            "2026-10-28T19:22Z - workday/BDO Canada: HTTPError "
            "HTTP Error 429: Too Many Requests")
        self.assertEqual(stamp, ("2026-10-28", "19:22"))
        # The payload must start at the board, not at the timestamp, or every
        # fast-lane board would be named "2026-10-28T19:22Z - workday".
        self.assertEqual(self.rc.BOARD_RE.match(rest).group(1).strip(),
                         "workday/BDO Canada")
        self.assertEqual(self.rc._run_of("  some other line"),
                         (None, "  some other line"))

    def _write_logs(self, d, utc):
        """Two logs whose runs share a UTC stamp, one error in the fast one."""
        with open(os.path.join(d, "radar.log"), "w") as fh:
            fh.write(f"# Job Radar - NEW SINCE LAST RUN - {utc}\n"
                     "_0 shown · 1 matched · 56429 scanned · 9 boards_\n")
        with open(os.path.join(d, "fast.log"), "w") as fh:
            fh.write(f"{utc} _0 shown · 1 matched · 11824 scanned · 520 boards_"
                     f"\n{utc} - workday/BDO Canada: HTTPError HTTP Error 429: "
                     "Too Many Requests\n")

    def test_scan_sees_the_fast_lane_and_keeps_the_lanes_apart(self):
        """The whole point of reading more than radar.log. The two logs here
        carry the SAME run stamp - the fast lane and a sweep both fire at :07 -
        so a key without the lane in it would add their errors together and
        report one run that never ran."""
        lanes = (("daily", "radar.log"), ("fast", "fast.log"))
        utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        with tempfile.TemporaryDirectory() as d:
            self._write_logs(d, utc)
            was, self.rc.HERE = self.rc.HERE, d
            try:
                runs, errs, boards, worst, day_of, *_ = self.rc.scan(2, lanes)
            finally:
                self.rc.HERE = was
        day = sorted({k[0] for k in runs})[0]
        self.assertEqual(runs[(day, "daily")], 1)
        self.assertEqual(runs[(day, "fast")], 1)
        self.assertEqual(errs[("fast", utc)], 1)
        self.assertNotIn(("daily", utc), errs)
        self.assertEqual(boards["workday/BDO Canada"], 1)
        self.assertEqual(worst, (1, utc, "fast"))

    # -- rotation ----------------------------------------------------------
    # logrotate.conf rotates *.log weekly with copytruncate, so at 03:17 every
    # Sunday radar.log/fast.log are emptied and the week moves to
    # radar.log-YYYY-MM-DD. scan() read the live files only, so for the ~2
    # hours until the next lane wrote a sweep line it found no runs at all and
    # main() returned 2 - "cannot tell". The watchdog pushed that to the phone
    # titled JOB RADAR IS BEING RATE-LIMITED on three consecutive Sundays:
    # 03:23 2026-11-22, 03:19 2026-11-29, 03:30 2026-12-06. None was a
    # throttle; the radar was polling normally throughout.

    def _rotated(self, d, utc, suffix="-2026-12-06", gz=False):
        """The Sunday shape: live logs truncated to nothing, week beside."""
        for name in ("radar.log", "fast.log"):
            open(os.path.join(d, name), "w").close()
        path = os.path.join(d, "radar.log" + suffix)
        opener = gzip.open if gz else open
        with opener(path, "wt") as fh:
            fh.write(f"# Job Radar - NEW SINCE LAST RUN - {utc}\n"
                     "  - workday/BMO: HTTPError HTTP Error 429: "
                     "Too Many Requests\n")

    def _scan(self, d, days=2):
        lanes = (("daily", "radar.log"), ("fast", "fast.log"))
        was, self.rc.HERE = self.rc.HERE, d
        try:
            return self.rc.scan(days, lanes)
        finally:
            self.rc.HERE = was

    def test_the_sunday_rotation_no_longer_reads_as_never_ran(self):
        utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        with tempfile.TemporaryDirectory() as d:
            self._rotated(d, utc)
            runs, errs, boards, *_ = self._scan(d)
        self.assertTrue(runs, "a truncated live log must not read as no runs")
        self.assertEqual(errs[("daily", utc)], 1)
        self.assertEqual(boards["workday/BMO"], 1)

    def test_a_compressed_generation_is_read_too(self):
        """delaycompress leaves only the newest generation plaintext; the
        other eleven are .gz, and a 3-day window can reach into them."""
        utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        with tempfile.TemporaryDirectory() as d:
            self._rotated(d, utc, suffix="-2026-11-29.gz", gz=True)
            runs, errs, *_ = self._scan(d)
        self.assertTrue(runs)
        self.assertEqual(errs[("daily", utc)], 1)

    def test_a_run_counted_in_two_generations_is_counted_once(self):
        """copytruncate can land a line in both the copy and the truncated
        original. day_of already guards the run count; this pins it."""
        utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        with tempfile.TemporaryDirectory() as d:
            self._rotated(d, utc)
            with open(os.path.join(d, "radar.log"), "w") as fh:
                fh.write(f"# Job Radar - NEW SINCE LAST RUN - {utc}\n")
            runs, *_ = self._scan(d)
        day = sorted({k[0] for k in runs})[0]
        self.assertEqual(runs[(day, "daily")], 1)

    def test_the_window_still_bounds_what_a_generation_contributes(self):
        """Reading 12 generations must not turn --days into a no-op."""
        old = "2026-01-02T03:04Z"
        utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        with tempfile.TemporaryDirectory() as d:
            self._rotated(d, utc)
            with open(os.path.join(d, "radar.log-2026-01-03"), "w") as fh:
                fh.write(f"# Job Radar - NEW SINCE LAST RUN - {old}\n"
                         "  - workday/BMO: HTTPError HTTP Error 429: "
                         "Too Many Requests\n")
            runs, errs, *_ = self._scan(d)
        self.assertEqual(sum(runs.values()), 1)
        self.assertNotIn(("daily", old), errs)

    def test_a_lane_with_no_generation_at_all_is_still_skipped(self):
        self.assertEqual(self.rc._generations("/nonexistent/refresh.log"), [])

    def test_the_watchdog_only_claims_a_throttle_when_ratecheck_says_so(self):
        """The second half of the same bug. ratecheck returning 2 meant
        CANNOT TELL, and the watchdog relabelled it as a throttle because the
        title was gated on "check 5 added a problem" rather than on the exit
        code. Fixing scan() removes today's cause; this removes the
        mislabelling for every future one."""
        with open(os.path.join(HERE, "watchdog.sh")) as fh:
            wd = fh.read()
        self.assertIn("throttled=1", wd)
        # Only the rc=1 arm of the case may set it.
        arms = (wd.split("ratecheck.py --days 2 --quiet")[1]
                .split("case $? in")[1].split("esac")[0])
        self.assertIn("1) throttled=1", arms)
        self.assertNotIn("throttled=1", arms.split("1) throttled=1")[1])
        # And the title must sit behind that flag, not behind "check 5 added
        # a problem", which is what rc=2 also satisfies.
        gate = wd.split('if [ "$before" -eq 0 ]')[1].split("\nfi")[0]
        self.assertLess(gate.index('"$throttled" -eq 1'),
                        gate.index("JOB RADAR IS BEING RATE-LIMITED"))
        # rc=2 reaches neither confident title - not the throttle claim, and
        # not "NOT RUNNING" either, since the radar was running fine.
        self.assertIn("JOB RADAR CHECK COULD NOT RUN", gate)

    def test_scan_skips_a_log_that_does_not_exist_yet(self):
        """refresh.log only appears the first Sunday the rebuild runs, and a
        missing lane log must not be an error - it was missing on 2026-10-28,
        which is when this gap was found."""
        utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        with tempfile.TemporaryDirectory() as d:
            self._write_logs(d, utc)
            was, self.rc.HERE = self.rc.HERE, d
            try:
                runs, *_ = self.rc.scan(2)              # the real LANES tuple
            finally:
                self.rc.HERE = was
        self.assertEqual({k[1] for k in runs}, {"daily", "fast"})

    def test_a_steady_trickle_in_the_fast_lane_still_alerts(self):
        """A tenant throttling the 5-minute lane 3 times in each of 156 runs
        never trips the per-RUN threshold of 5, and loses 468 queries a day.
        The per-DAY threshold is what catches it, and 20 sits in the gap
        between every real incident (29, 38, 39, 156, 222, 222) and every
        quiet day (0 or 2)."""
        self.assertLess(3, self.rc.PER_SWEEP_ALERT)
        self.assertLess(self.rc.PER_DAY_ALERT, 29)
        self.assertGreater(self.rc.PER_DAY_ALERT, 2)


class TestFetchcore(unittest.TestCase):
    """The transport layer's pure half - the HTML and date helpers.

    strip_html feeds the scorer, so a change here moves every score in the
    tracker. It had no tests until the module boundaries were drawn, which is
    also when drop_scripts() was pulled out of it.
    """

    def test_script_bodies_are_not_prose(self):
        """A Global Relay posting arrived as 25,588 characters of Google Tag
        Manager config in which 'Kubernetes' appeared only inside a JS string.
        The tag stripper alone turns that into keywords the scorer believes."""
        self.assertEqual(
            fc.strip_html('<div>Role</div><script>var kw="Kubernetes";'
                          '</script><p>Terraform</p>'),
            " Role Terraform ")

    def test_numeric_entities_are_folded_to_ascii(self):
        """WordPress REST titles came through as 'Business Analyst &#8211;
        Senior' - visible in the tracker and in push notifications."""
        self.assertEqual(fc.strip_html("Business Analyst &#8211; Senior"),
                         "Business Analyst - Senior")

    def test_named_entities_are_unescaped(self):
        self.assertEqual(fc.strip_html("<b>R&amp;D</b>&nbsp;Lead"), " R&D Lead")

    def test_entities_outside_the_fold_table_survive_as_unicode(self):
        """&#8230; is folded to '...' by hand, but &hellip; is not in the
        table and html.unescape gives the real character. Asserted because it
        is asymmetric, not because it is ideal."""
        self.assertEqual(fc.strip_html("Dev&#x27;s &hellip; team"),
                         "Dev's \u2026 team")

    def test_empty_input_never_raises(self):
        for x in ("", None):
            with self.subTest(x=x):
                self.assertEqual(fc.strip_html(x), "")
                self.assertEqual(fc.drop_scripts(x), "")

    def test_drop_scripts_keeps_the_markup(self):
        """verify_tracked searches a page for 'no longer accepting
        applications'. It needs the script bodies gone and the tags left, so
        this is not strip_html."""
        self.assertEqual(fc.drop_scripts("<script>x</script><!--c--><b>keep</b>"),
                         "  <b>keep</b>")

    def test_drop_scripts_removes_scripts_before_comments(self):
        """The order is observable on malformed HTML: a comment that opens
        before a <script> and closes inside its body. Script-first is the
        choice, because strip_html - which feeds the scorer and the golden
        master - has always done it that way. Measured over 60 real tracked
        pages, the two orders produced identical output on all of them."""
        self.assertEqual(fc.drop_scripts("a <!-- <script> --> b </script> c"),
                         "a <!--   c")

    def test_TAG_is_public_because_it_strips_without_a_space(self):
        """SuccessFactors renders a title across adjacent spans, so inserting
        a space the way strip_html does would split words."""
        html = "<span>Cloud</span><span>Engineer</span>"
        self.assertEqual(fc.TAG.sub("", html), "CloudEngineer")
        self.assertEqual(fc.strip_html(html), " Cloud Engineer ")

    def test_long_date_is_locale_independent(self):
        """cron runs with a minimal environment, so strptime('%B') would make
        the date silently None on exactly the runs that matter. Amazon also
        space-pads to a fixed width."""
        self.assertEqual(fc.long_date("September  1, 2026"), "2026-09-01")
        self.assertEqual(fc.long_date("October 23, 2026"), "2026-10-23")

    def test_long_date_returns_empty_not_none(self):
        """days_ago() is called on the result, and '' is what it tolerates."""
        for x in ("not a date", "Smarch 3, 2026", "", None):
            with self.subTest(x=x):
                self.assertEqual(fc.long_date(x), "")

    def test_days_ago_tolerates_junk(self):
        for x in (None, "", "x"):
            with self.subTest(x=x):
                self.assertIsNone(fc.days_ago(x))

    def test_job_is_the_one_record_shape(self):
        """Every adapter returns a list of these, and the whole pipeline
        indexes them by these keys."""
        j = fc.job("src", "co", "title", None, "url")
        self.assertEqual(sorted(j), ["age", "blob", "company", "hyd",
                                     "location", "offices", "posted",
                                     "source", "title", "updated", "url"])
        self.assertEqual(j["location"], "")
        self.assertEqual(j["posted"], "")
        self.assertEqual(j["updated"], "")
        self.assertEqual(j["offices"], [])
        self.assertIsNone(j["age"])


class TestAdaptersContract(unittest.TestCase):
    """The package's own surface - no network.

    An adapter that is importable but not wired into the registry loses a
    whole platform in silence, which is the failure these assert against.
    """

    def test_every_adapter_has_its_fetch_function(self):
        for name, fn in adapters.ADAPTERS.items():
            with self.subTest(name=name):
                self.assertIs(fn, getattr(adapters.platform(name),
                                          "fetch_" + name))

    def test_registry_matches_the_modules_on_disk(self):
        """A module that is importable but not wired in loses a whole platform
        in silence. The package __init__ refuses to import in that case; this
        asserts the same thing from the outside, off the filesystem."""
        on_disk = {os.path.basename(f)[:-3]
                   for f in glob.glob(os.path.join(HERE, "adapters", "*.py"))
                   if not os.path.basename(f).startswith("_")}
        self.assertEqual(set(adapters.ADAPTERS), on_disk)
        self.assertEqual(len(adapters.ADAPTERS), 23)

    def test_hydrators_are_a_subset_and_callable(self):
        self.assertLessEqual(set(adapters.HYDRATORS), set(adapters.ADAPTERS))
        for name, fn in adapters.HYDRATORS.items():
            with self.subTest(name=name):
                self.assertTrue(callable(fn))

    def test_expand_is_identity_without_a_fan_out(self):
        """Most platforms have an 'all jobs' view, so the target is the task."""
        self.assertEqual(adapters.expand("greenhouse", {"t": 1}), [{"t": 1}])
        self.assertEqual(adapters.expand("not-a-platform", {"t": 1}), [{"t": 1}])

    def test_expand_gives_workday_one_task_per_tenant(self):
        """Workday used to be swept once per search term, 13 tasks a tenant.
        It now reads the whole Canadian list in one empty query, so a tenant
        is one task again - and fetch_workday decides per tenant whether that
        read is possible, which expand cannot know."""
        out = adapters.expand("workday", {"t": 1})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["_query"], "")
        self.assertEqual(out[0]["t"], 1)

    def test_the_keyword_terms_are_still_there_as_the_fallback(self):
        """Deleting them would drop the only read that works on a challenged
        tenant, and the only bounded read on a tenant with no country facet."""
        W = adapters.platform("workday")
        self.assertEqual(len(W.WD_QUERIES), 13)
        self.assertEqual(W.WD_WORST_REQUESTS_PER_BOARD, 1 + len(W.WD_QUERIES))

    def test_expand_reads_taleo_queries_off_the_target(self):
        """Taleo facets are per-employer, so the queries live in the target.
        The default is category 177, Information Technology."""
        self.assertEqual(adapters.expand("taleo", {"base": "b"}),
                         [{"base": "b", "_query": ("category", "177")}])
        got = adapters.expand("taleo", {"base": "b",
                                        "queries": [["keywords", "sre"]]})
        self.assertEqual(got[0]["_query"], ("keywords", "sre"))

    def test_platform_resolves_a_name_to_its_module(self):
        self.assertEqual(adapters.platform("ashby").__name__, "adapters.ashby")
        self.assertIsNone(adapters.platform("not-a-platform"))

    def test_successfactors_identifies_both_result_shapes(self):
        """hunt.py used to test SF_ROW and SF_TILE itself to decide whether a
        careers page was an RMK site. RMK renders results as either."""
        sf = adapters.platform("successfactors")
        self.assertTrue(sf.looks_like('<table><tr class="data-row">x</tr></table>'))
        self.assertTrue(sf.looks_like('<ul><li class="job-tile foo">x</li></ul>'))
        for x in ("<p>careers</p>", "", None):
            with self.subTest(x=x):
                self.assertFalse(sf.looks_like(x))


class TestSuccessFactorsFeed(unittest.TestCase):
    """RMK's whole-board RSS feed - the "feed": true target mode. No network.

    Deloitte Canada is only reachable this way: its search page renders no
    rows server-side and the XHR endpoint it uses is robots-disallowed.
    """

    def setUp(self):
        self.sf = adapters.platform("successfactors")

    def test_a_feed_target_is_not_fanned_out_per_keyword(self):
        """Ten tasks would mean ten copies of the same 9 MB download."""
        tok = {"base": "https://careers.deloitte.ca", "feed": True}
        self.assertEqual(adapters.expand("successfactors", tok), [tok])

    def test_a_search_target_is_still_fanned_out(self):
        out = adapters.expand("successfactors", {"base": "b"})
        self.assertEqual(len(out), len(self.sf.SF_QUERIES))
        self.assertEqual({q["_query"] for q in out}, set(self.sf.SF_QUERIES))

    def test_the_whole_description_survives_the_tag_stripper(self):
        """The trap this adapter exists to avoid.

        <description> is a CDATA block of ESCAPED html, so its only literal
        angle brackets are the CDATA delimiters - and fc.TAG is
        <[^>]+>, which therefore matches the entire description as ONE tag.
        Strip first and a 14 KB job description becomes one space, leaving
        every posting to be scored on its title alone. Unescaping first is
        load-bearing, not tidiness.
        """
        item = ("<item><description><![CDATA[&lt;p&gt;We run &lt;b&gt;"
                "Kubernetes&lt;/b&gt; on AWS with Terraform.&lt;/p&gt;]]>"
                "</description></item>")
        raw = re.search(r"<description>(.*)</description>", item).group(1)
        self.assertEqual(len(fc.strip_html(raw)), 1)      # the bug
        got = fc.strip_html(self.sf._feed_field(item, "description"))
        self.assertIn("Kubernetes", got)
        self.assertIn("Terraform", got)
        self.assertNotIn("<", got)
        self.assertNotIn("&lt;", got)

    def test_a_field_outside_cdata_is_unescaped_too(self):
        item = "<item><title>Ops &amp; Platform (M&amp;A)</title></item>"
        self.assertEqual(self.sf._feed_field(item, "title"),
                         "Ops & Platform (M&A)")

    def test_a_missing_field_is_empty_not_none(self):
        self.assertEqual(self.sf._feed_field("<item></item>", "link"), "")

    def test_namespaced_fields_are_readable(self):
        item = "<item><g:location>Calgary, AB, CA, T2P 5C5</g:location></item>"
        self.assertEqual(self.sf._feed_field(item, "g:location"),
                         "Calgary, AB, CA, T2P 5C5")

    def test_postal_codes_and_repeats_leave_the_location(self):
        """Noise in the tracker and in a push notification. Verified against
        all 18 distinct values on Deloitte's board: no classification moves."""
        for raw, want in (
                ("Toronto, ON, CA, M5H 0A9", "Toronto, ON, CA"),
                ("Toronto, ON, ON, CA, M5H 0A9", "Toronto, ON, CA"),
                ("Calgary, AB, AB, CA, T2P 5C5", "Calgary, AB, CA"),
                ("St. John's, NL, CA, A1B 3M2", "St. John's, NL, CA"),
                ("", "")):
            with self.subTest(raw=raw):
                self.assertEqual(self.sf._feed_loc(raw), want)

    def test_tidying_a_location_never_changes_its_bucket(self):
        for raw in ("Toronto, ON, CA, M5H 0A9", "Montréal, QC, CA, H3B 4T9",
                    "Vancouver, BC, CA, V7X 1P4", "Halifax, NS, CA, B3J 3R7"):
            with self.subTest(raw=raw):
                self.assertEqual(jr.classify_location(raw),
                                 jr.classify_location(
                                     self.sf._feed_loc(raw)))
                self.assertEqual(jr.provinces_of(raw),
                                 jr.provinces_of(
                                     self.sf._feed_loc(raw)))

    def test_a_postal_code_is_not_mistaken_for_a_city(self):
        """SF_POSTAL must match a postal code and nothing that reads as
        placename - 'Quebec City' and a bare province must survive."""
        self.assertTrue(self.sf.SF_POSTAL.match("M5H 0A9"))
        self.assertTrue(self.sf.SF_POSTAL.match("T2P5C5"))
        for keep in ("Toronto", "ON", "CA", "Quebec City", "St. John's"):
            with self.subTest(keep=keep):
                self.assertFalse(self.sf.SF_POSTAL.match(keep))


class TestWorkdayLocationFallback(unittest.TestCase):
    """Tenants that send no locationsText.

    Thomson Reuters sent it empty on all 78 of its postings and Accenture on
    all 156 Canadian ones, so every row classified as OTHER and both boards
    contributed nothing while reporting no error. Each fixture below is a real
    posting off the live API.
    """

    wd = staticmethod(lambda: adapters.platform("workday"))

    def test_locationsText_still_wins_when_present(self):
        self.assertEqual(self.wd().wd_location(
            {"locationsText": "Toronto, ON, CAN",
             "bulletFields": ["R1", "Elsewhere"],
             "externalPath": "/job/Nowhere/X_R1"}), "Toronto, ON, CAN")

    def test_thomson_reuters_single_site(self):
        """bulletFields = [city, region, reqId]; the req id must not survive."""
        got = self.wd().wd_location(
            {"locationsText": "", "bulletFields": ["Toronto", "Ontario", "JREQ204759"],
             "externalPath": "/job/Canada-Toronto-Ontario/Privacy-Operations-Engineer_JREQ204759-1"})
        self.assertEqual(got, "Toronto, Ontario, Canada")
        self.assertEqual(jr.classify_location(got), ("CA", True))

    def test_thomson_reuters_multi_site_keeps_canada(self):
        """The real regression. This req is open in Toronto, but its path says
        United-States-of-America, which alone classifies US-ONLY and would
        drop it. The bulletFields carry the full city list."""
        p = {"locationsText": "",
             "bulletFields": ["Ann Arbor; Frisco; Toronto; Eagan",
                              "Michigan; Texas; Ontario; Minnesota", "JREQ204694"],
             "externalPath": "/job/United-States-of-America-Eagan-Minnesota/Software-Engineer_JREQ204694"}
        got = self.wd().wd_location(p)
        self.assertIn("Toronto", got)
        self.assertEqual(jr.classify_location(got), ("CA", True))
        # path alone would have lost it
        self.assertEqual(jr.classify_location(
            self.wd()._wd_path_location(p["externalPath"])), ("US-ONLY", False))

    def test_accenture_recovers_the_city_from_the_path(self):
        """Accenture's bulletFields say "Location Negotiable" - true but
        useless. The path carries the office."""
        got = self.wd().wd_location(
            {"locationsText": "", "bulletFields": ["R00360485", "Location Negotiable"],
             "externalPath": "/job/Ottawa-150-Elgin-St-Corp/Cloud-DevOps-Specialist_R00360485"})
        self.assertIn("Ottawa", got)
        self.assertEqual(jr.classify_location(got), ("CA", True))

    def test_req_ids_are_dropped_by_shape_not_position(self):
        """Accenture puts the req id in slot 0, Thomson Reuters in slot 2, so a
        fixed index cannot work."""
        for rid in ("JREQ204759", "R00360485", "ATCI-5447017-S1998490", "R-6461"):
            with self.subTest(rid=rid):
                self.assertTrue(self.wd().WD_REQID.match(rid))

    def test_a_street_address_is_not_a_req_id(self):
        """"Toronto - 100 Adelaide St W" has digits. It has lower case too,
        which is what separates it from a req id."""
        for loc in ("Toronto - 100 Adelaide St W", "Mississauga, 1 City Centre, Dcn",
                    "Montreal 5 Place Ville Marie Corp"):
            with self.subTest(loc=loc):
                self.assertFalse(self.wd().WD_REQID.match(loc))
        got = self.wd().wd_location(
            {"locationsText": "", "bulletFields": ["Toronto - 100 Adelaide St W"],
             "externalPath": ""})
        self.assertEqual(got, "Toronto - 100 Adelaide St W")

    def test_path_dashes_become_spaces(self):
        """The classifier reads the dashed form as OTHER and the spaced form as
        US-ONLY. Labelling a US posting US is the point of using the path."""
        self.assertEqual(jr.classify_location(
            "United-States-of-America-Eagan-Minnesota"), ("OTHER", False))
        self.assertEqual(self.wd()._wd_path_location(
            "/job/United-States-of-America-Eagan-Minnesota/X_1"),
            "United States of America Eagan Minnesota")

    def test_path_location_ignores_anything_not_a_job_path(self):
        for path in ("", None, "/", "/jobs/123", "/job"):
            with self.subTest(path=path):
                self.assertEqual(self.wd()._wd_path_location(path), "")

    def test_repeated_words_are_collapsed(self):
        """Bullets and path overlap; without this the location reads
        "Toronto, Ontario, Canada Toronto Ontario"."""
        self.assertEqual(self.wd()._dedupe_words(
            "Toronto, Ontario, Canada Toronto Ontario"), "Toronto, Ontario, Canada")

    def test_a_posting_with_no_geography_at_all_yields_empty(self):
        self.assertEqual(self.wd().wd_location({}), "")
        self.assertEqual(self.wd().wd_location(
            {"locationsText": "", "bulletFields": ["R00360485"],
             "externalPath": ""}), "")


class TestFastLaneRanking(unittest.TestCase):
    """How the 5-minute lane picks its boards, rewritten 2026-11-02.

    Before that the lane was "every board that produced in the last full
    sweep", which made one quiet Sunday enough to evict a board that produces
    every week - and did: it fell 100 -> 71 in a single rebuild, inside the
    40% shrink guard, with every check green.
    """

    def _mf(self):
        return _mod("make_fast", "make_fast.py")

    def _db(self, rows):
        """An in-memory `seen` + `board_health` holding exactly `rows`."""
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE seen(url, title, company, first_seen)")
        conn.execute("CREATE TABLE board_health(board, best_count)")
        for i, (co, title, day) in enumerate(rows):
            conn.execute("INSERT INTO seen VALUES(?,?,?,?)",
                         (f"u{i}", title, co, day))
        return conn

    def test_days_outrank_a_single_burst(self):
        """The whole point of counting days before postings. A board that
        dumped five reqs on one Tuesday is not a board to poll every five
        minutes; one posting on three separate days is."""
        mf = self._mf()
        rows = ([("burst", "DevOps Engineer", "2026-11-01T10:00:00+00:00")] * 5
                + [("steady", "DevOps Engineer", f"2026-10-3{d}T10:00:00+00:00")
                   for d in (0, 1)]
                + [("steady", "DevOps Engineer", "2026-11-01T10:00:00+00:00")])
        hist = mf.history(self._db(rows), 30,
                          now=datetime(2026, 11, 2, tzinfo=timezone.utc))
        self.assertEqual(hist["steady"][0], 3)
        self.assertEqual(hist["burst"][0], 1)
        self.assertGreater(hist["burst"][1], hist["steady"][1],
                           "precondition: the burst has MORE postings")
        full = {"greenhouse": ["steady", "burst"]}
        _fast, ranked = mf.rank(full, hist, {}, set(), target=1)
        self.assertEqual(ranked[0][5:7], ("greenhouse", "steady"))

    def test_history_is_rejudged_by_the_live_gate(self):
        """`seen` records what passed the gate ON THE DAY. The first build of
        this ranking promoted abcellera, Dexterra, City of Toronto and the
        Government of Alberta straight back into the fast lane, because their
        rows predate the veto groups that now reject them."""
        mf = self._mf()
        rows = [("goodco", "DevOps Engineer", "2026-11-01T10:00:00+00:00"),
                ("badco", "IT Operations Analyst II",
                 "2026-11-01T10:00:00+00:00"),
                ("badco", "Water/Wastewater Infrastructure Specialist",
                 "2026-11-01T10:00:00+00:00")]
        conn = self._db(rows)
        now = datetime(2026, 11, 2, tzinfo=timezone.utc)
        raw = mf.history(conn, 30, now=now)
        self.assertIn("badco", raw, "precondition: unfiltered history keeps it")
        gated = mf.history(conn, 30, now=now,
                           keep=lambda t, c: bool(jr.title_match(t, c)[0]))
        self.assertIn("goodco", gated)
        self.assertNotIn("badco", gated,
                         "a board whose postings are all vetoed must not earn "
                         "a 5-minute slot on them")

    def test_proven_relevance_outranks_req_volume(self):
        """The lane is a fixed size, so its tail is always boards with no
        recent production - and ranking that tail on req count alone handed
        slots to AECOM, Artelia and Continental, large civil-engineering and
        staffing firms whose postings this tool vetoes by design."""
        mf = self._mf()
        full = {"smartrecruiters": ["aecom", "smallbutreal"]}
        vol = {"smartrecruiters/aecom": 900,
               "smartrecruiters/smallbutreal": 3}
        _fast, ranked = mf.rank(full, {}, vol, set(), target=1,
                                ever={"smallbutreal"})
        self.assertEqual(ranked[0][6], "smallbutreal",
                         "req volume beat proven relevance")

    def test_volume_still_breaks_a_tie_with_no_other_evidence(self):
        mf = self._mf()
        full = {"greenhouse": ["big", "small"]}
        vol = {"greenhouse/big": 500, "greenhouse/small": 1}
        _fast, ranked = mf.rank(full, {}, vol, set(), target=1, ever=set())
        self.assertEqual(ranked[0][6], "big")

    def test_never_fast_platforms_cannot_be_ranked_in(self):
        """jobbank honours a Crawl-delay, insightglobal is Cloudflare-fronted,
        and workday throttled us to 62,093 429s a day on 2026-11-16. All
        three are 30-minute-lane only however well they produce - and they
        produce well, which is why `hist` here gives them the best records in
        the set and the assertion is still that they stay out."""
        mf = self._mf()
        full = {"jobbank": [{"name": "jb"}], "insightglobal": [{"name": "ig"}],
                "workday": [{"name": "wd", "tenant": "t", "cluster": "wd3",
                             "site": "s"}],
                "greenhouse": ["ok"]}
        hist = {"jb": (9, 9), "ig": (9, 9), "wd": (9, 9), "ok": (1, 1)}
        fast, _r = mf.rank(full, hist, {}, set(), target=10)
        self.assertEqual(fast["jobbank"], [])
        self.assertEqual(fast["insightglobal"], [])
        self.assertEqual(fast["workday"], [])
        self.assertEqual(fast["greenhouse"], ["ok"])

    def test_the_never_fast_list_still_holds_its_three(self):
        """A floor on the list itself. Dropping an entry here does not fail
        anything until the next Sunday rebuild quietly puts 377 Workday tasks
        back on a lane that fires every five minutes."""
        mf = self._mf()
        for platform in ("jobbank", "insightglobal", "workday"):
            self.assertIn(platform, mf.NEVER_FAST)

    def test_feed_boards_are_excluded_by_shape(self):
        """A successfactors "feed": true target downloads the whole board -
        Deloitte's is 9.16 MB - which is the wrong trade at 156 sweeps a day."""
        mf = self._mf()
        full = {"successfactors": [{"name": "deloitte", "feed": True},
                                   {"name": "ordinary"}]}
        hist = {"deloitte": (9, 9), "ordinary": (1, 1)}
        fast, _r = mf.rank(full, hist, {}, set(), target=10)
        self.assertEqual([t["name"] for t in fast["successfactors"]],
                         ["ordinary"])

    def test_the_sort_is_total_so_rebuilds_are_byte_identical(self):
        """Every tie resolved, so a diff in git means the evidence changed
        rather than that dict iteration order did."""
        mf = self._mf()
        full = {"greenhouse": ["a", "b", "c"], "lever": ["a", "d"]}
        args = (full, {}, {}, set())
        first = mf.rank(*args, target=3)[1]
        for _ in range(5):
            self.assertEqual(mf.rank(*args, target=3)[1], first)

    def test_targets_order_is_preserved_in_the_output(self):
        """Emitted in targets.json order, not rank order, so a week-on-week
        diff shows which boards moved instead of re-ordering all 100."""
        mf = self._mf()
        full = {"greenhouse": ["first", "second", "third"]}
        hist = {"third": (5, 5), "first": (1, 1)}
        fast, _r = mf.rank(full, hist, {}, set(), target=2)
        self.assertEqual(fast["greenhouse"], ["first", "third"])


class TestMakeFastCoverage(unittest.TestCase):
    """make_fast.py must know every platform in targets.json.

    A platform missing from TOKEN_SRC/DICT_SRC is silently absent from the
    5-minute lane - no error, just a board that only ever gets the 30-minute
    pass. `avature` and `teamtailor` each did this, and ARCHITECTURE.md records
    that the fix was to run the both-ways diff BY HAND when adding a platform.
    Doing it by hand is what failed twice, so it is a test now.
    """

    def _mf(self):
        return _mod("make_fast", "make_fast.py")

    def test_every_board_key_in_targets_is_known_to_make_fast(self):
        mf = self._mf()
        known = set(mf.TOKEN_SRC) | set(mf.DICT_SRC)
        keys = {k for k, v in json.load(open(jr.TARGETS)).items()
                if isinstance(v, list) and not k.startswith("_")
                and k != "devops_vendors"}
        self.assertEqual(keys - known, set(),
                         "platforms in targets.json that make_fast ignores")

    def test_make_fast_names_no_platform_that_does_not_exist(self):
        mf = self._mf()
        known = set(mf.TOKEN_SRC) | set(mf.DICT_SRC)
        self.assertEqual(known - set(adapters.ADAPTERS), set(),
                         "make_fast names platforms with no adapter")

    def test_the_two_lists_do_not_overlap(self):
        """A key in both would be filtered twice, by two different shapes."""
        mf = self._mf()
        self.assertEqual(set(mf.TOKEN_SRC) & set(mf.DICT_SRC), set())


class TestBreezy(unittest.TestCase):
    """The Breezy adapter. Fixtures are the live auctria board, trimmed."""

    bz = staticmethod(lambda: adapters.platform("breezy"))

    def test_a_full_location_reads_city_region_country(self):
        self.assertEqual(self.bz()._bz_loc(
            {"city": "Vancouver", "state": {"id": "BC", "name": "British Columbia"},
             "country": {"name": "Canada", "id": "CA"}}),
            "Vancouver, British Columbia, Canada")

    def test_country_only_is_allowed(self):
        """Auctria's remote DevOps req gives nothing finer than Canada."""
        got = self.bz()._bz_loc({"country": {"name": "Canada", "id": "CA"},
                                 "is_remote": True})
        self.assertEqual(got, "Remote - Canada")
        self.assertEqual(jr.classify_location(got), ("CA", True))

    def test_remote_is_not_prefixed_twice(self):
        self.assertEqual(self.bz()._bz_loc(
            {"city": "Remote", "is_remote": True}), "Remote")

    def test_a_non_dict_location_is_not_a_crash(self):
        for bad in (None, "Toronto", 7, []):
            with self.subTest(bad=bad):
                self.assertEqual(self.bz()._bz_loc(bad), "")

    def test_the_ld_json_regex_finds_a_jobposting_block(self):
        html = ('<html><script type="application/ld+json">'
                '{"@type":"JobPosting","description":"<p>We use Terraform</p>",'
                '"datePosted":"2026-10-13"}</script></html>')
        m = list(self.bz().BZ_LD.finditer(html))
        self.assertEqual(len(m), 1)
        d = json.loads(m[0].group(1))
        self.assertEqual(d["@type"], "JobPosting")
        self.assertEqual(fc.strip_html(d["description"]).strip(), "We use Terraform")

    def test_breezy_is_wired_with_a_hydrator(self):
        """The list call has no description, so without a hydrator every
        Breezy posting would be scored on its title alone."""
        self.assertIn("breezy", adapters.ADAPTERS)
        self.assertIn("breezy", adapters.HYDRATORS)


class TestPlatformGoneDark(unittest.TestCase):
    """selftest's coverage check, added 2026-12-14.

    The question that produced it: what happens if all 59 Workday tenants go
    dark? Nothing did, for up to three days. The accepted-refusal ceilings
    were sized to tolerate a fully dark platform deliberately - a dark run is
    exactly 59 lines and ratecheck tests `> 59`, so with 59 tenants the
    per-run ceiling cannot be reached at all. floorcheck needs a 60% collapse
    and Workday is worth about 19% of a paced run. board_health needs 3
    consecutive failures per board and runs weekdays at 06:50. Coverage - how
    many boards actually ANSWERED - was measured by nothing.
    """

    @classmethod
    def setUpClass(cls):
        cls.st = _mod("st_dark", "selftest.py")

    @staticmethod
    def _rows(bad, total, plat="workday"):
        return [(plat, 1 if i < bad else 0) for i in range(total)]

    def test_a_total_blackout_is_caught(self):
        ok, detail = self.st.dark_verdict(self._rows(59, 59))
        self.assertFalse(ok)
        self.assertIn("workday 59/59", detail)

    def test_todays_partial_challenge_is_not_a_blackout(self):
        """Measured 2026-12-14: 32 of 59, which is normal and must stay quiet
        or the check trains you to ignore it."""
        ok, _ = self.st.dark_verdict(self._rows(32, 59))
        self.assertTrue(ok)

    def test_the_worst_run_on_record_is_still_not_a_blackout(self):
        """Across 49 board_health runs the whole radar's fetch errors peaked
        at 43. Crediting every one of them to Workday - which overstates it,
        since other platforms contributed - that is the high water mark the
        floor has to clear."""
        ok, _ = self.st.dark_verdict(self._rows(43, 59))
        self.assertTrue(ok)

    def test_the_trip_point_is_where_the_arithmetic_puts_it(self):
        """59 x 0.9 = 53.1, so 53 passes and 54 fires. Pinned because the
        margin above the observed worst is the whole safety argument."""
        self.assertTrue(self.st.dark_verdict(self._rows(53, 59))[0])
        self.assertFalse(self.st.dark_verdict(self._rows(54, 59))[0])

    def test_a_small_platform_cannot_trip_it(self):
        """wpjobs is 1 of 2 failing - 50%, the second-worst in the table - and
        a fraction of 2 is not a fraction. Same reasoning as floorcheck's
        MIN_BASELINE."""
        ok, detail = self.st.dark_verdict(self._rows(2, 2, "wpjobs"))
        self.assertTrue(ok)
        self.assertIn("no platform has", detail)

    def test_a_small_platform_does_not_mask_a_dark_big_one(self):
        rows = self._rows(2, 2, "wpjobs") + self._rows(59, 59)
        ok, detail = self.st.dark_verdict(rows)
        self.assertFalse(ok)
        self.assertIn("workday", detail)
        self.assertNotIn("wpjobs", detail)

    def test_two_dark_platforms_are_both_named(self):
        rows = self._rows(59, 59) + self._rows(20, 21, "rippling")
        ok, detail = self.st.dark_verdict(rows)
        self.assertFalse(ok)
        self.assertIn("workday", detail)
        self.assertIn("rippling", detail)

    def test_an_empty_table_is_not_a_failure(self):
        """A fresh checkout has no board_health rows, and a monitor that
        fails on no data is a monitor nobody keeps."""
        ok, _ = self.st.dark_verdict([])
        self.assertTrue(ok)

    def test_a_null_error_count_reads_as_healthy(self):
        rows = [("workday", None)] * 59
        ok, detail = self.st.dark_verdict(rows)
        self.assertTrue(ok)
        self.assertIn("0/59", detail)

    def test_the_healthy_detail_names_the_worst_platform(self):
        rows = self._rows(4, 208, "greenhouse") + self._rows(32, 59)
        ok, detail = self.st.dark_verdict(rows)
        self.assertTrue(ok)
        self.assertIn("worst workday 32/59", detail)
        self.assertIn("2 platforms judged", detail)

    def test_the_check_is_wired_into_selftest_tier_three(self):
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        self.assertIn('@check(3, "no platform has gone dark")', st)
        self.assertIn("return dark_verdict(rows)", st)

    def test_the_check_counts_failures_not_postings(self):
        """last_count is deliberately sticky - board_health updates only
        `errors` and `checked` on a failed sample, which is what stopped RBC,
        BMO, TD Bank and CIBC being pruned during the 2026-11-18 throttle. A
        coverage metric built on last_count would be blind by construction."""
        with open(os.path.join(HERE, "board_health.py")) as fh:
            bh = fh.read()
        err_write = bh.split("if pend_err:")[1].split("if pend_ok:")[0]
        self.assertNotIn("last_count=excluded.last_count", err_write)
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        self.assertIn("SELECT platform, errors FROM board_health", st)

    def test_the_morning_check_reports_coverage_too(self):
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            mc = fh.read()
        self.assertIn("did NOT answer their last health check", mc)
        self.assertIn("selftest.DARK_FRAC", mc)


class TestBambooHR(unittest.TestCase):
    """The BambooHR adapter, added 2026-12-14. Fixtures are the live opalrt,
    euna, paybyphone and bgcengineering boards, trimmed."""

    bh = staticmethod(lambda: adapters.platform("bamboohr"))

    # -- _loc: two alternative location fields, not a field and a dead twin --

    def test_the_primary_location_is_city_and_state(self):
        self.assertEqual(self.bh()._loc(
            {"location": {"city": "Montreal", "state": "Quebec"}}),
            "Montreal, Quebec")

    def test_a_province_name_is_enough_to_classify_canadian(self):
        """The list call carries no country at all, so the province name is
        the only thing standing between a Montreal req and OTHER."""
        for city, state in (("Montreal", "Quebec"), ("Oakville", "Ontario"),
                            ("Vancouver", "British Columbia")):
            with self.subTest(city=city):
                got = self.bh()._loc({"location": {"city": city,
                                                   "state": state}})
                self.assertEqual(jr.classify_location(got), ("CA", True))

    def test_an_empty_location_falls_back_to_atslocation(self):
        """13 of 119 postings across the four boards are this shape. Reading
        only `location` hands every one of them an empty string, and an empty
        string classifies OTHER and is dropped in pass 1 - before hydrate, and
        without being reported as suppressed anywhere."""
        got = self.bh()._loc({
            "location": {"city": None, "state": None},
            "atsLocation": {"country": "United Kingdom", "state": None,
                            "province": None, "city": "Edinburgh"}})
        self.assertEqual(got, "Edinburgh, United Kingdom")
        self.assertEqual(jr.classify_location(got), ("OTHER", False))

    def test_the_fallback_reads_province_as_well_as_state(self):
        """atsLocation carries BOTH keys and fills whichever suits the
        country, so `state`-only would lose the province on exactly the rows
        that matter - a Canadian posting filed as free text."""
        got = self.bh()._loc({
            "location": {},
            "atsLocation": {"country": "Canada", "state": None,
                            "province": "Alberta", "city": "Calgary"}})
        self.assertEqual(got, "Calgary, Alberta, Canada")
        self.assertEqual(jr.classify_location(got), ("CA", True))

    def test_the_fallback_keeps_a_country_only_row_out_of_canada(self):
        """Euna files two Solutions Consultant reqs with nothing but
        country: United States."""
        got = self.bh()._loc({"location": {}, "atsLocation":
                              {"country": "United States", "city": None,
                               "state": None, "province": None}})
        self.assertEqual(jr.classify_location(got), ("US-ONLY", False))

    def test_both_location_fields_empty_is_an_empty_string(self):
        for shape in ({}, {"location": None, "atsLocation": None},
                      {"location": {}, "atsLocation": {}},
                      {"location": {"city": None, "state": None},
                       "atsLocation": {"country": None, "city": None,
                                       "state": None, "province": None}}):
            with self.subTest(shape=shape):
                self.assertEqual(self.bh()._loc(shape), "")

    def test_the_primary_wins_when_both_are_populated(self):
        self.assertEqual(self.bh()._loc(
            {"location": {"city": "Montreal", "state": "Quebec"},
             "atsLocation": {"country": "Japan", "city": "Tokyo"}}),
            "Montreal, Quebec")

    # -- the list has no date, which is what makes hydrate load-bearing -----

    LIST = {"result": [
        {"id": "631", "jobOpeningName": " DevOps ",
         "departmentLabel": "5100 - OPERATIONS - MONTREAL",
         "employmentStatusLabel": "Permanent",
         "location": {"city": "Montreal", "state": "Quebec"},
         "atsLocation": {"country": None, "state": None, "province": None,
                         "city": None},
         "isRemote": None, "locationType": "0", "datePosted": None}]}

    _UNSET = object()

    def _fetch(self, payload=_UNSET):
        bh = self.bh()
        if payload is self._UNSET:
            payload = self.LIST
        was, bh.req = bh.req, lambda *a, **k: payload
        try:
            return bh.fetch_bamboohr("opalrt")
        finally:
            bh.req = was

    def test_pass_one_reports_age_unknown_rather_than_guessing(self):
        """Every datePosted in /careers/list is null. Reporting age None is
        what lets main() re-apply --max-age after hydrate; inventing a date
        here would let a seventeen-month-old req through as fresh."""
        j = self._fetch()[0]
        self.assertIsNone(j["age"])
        self.assertEqual(j["posted"], "")

    def test_the_title_is_stripped_and_the_url_is_the_share_url(self):
        j = self._fetch()[0]
        self.assertEqual(j["title"], "DevOps")
        self.assertEqual(j["url"], "https://opalrt.bamboohr.com/careers/631")

    def test_the_hydrate_key_carries_the_tenant_and_the_id(self):
        self.assertEqual(self._fetch()[0]["hyd"], ("bamboohr", "opalrt", "631"))

    def test_the_department_label_reaches_the_blob(self):
        """It is the only extra signal the list gives, and it names the site."""
        self.assertIn("OPERATIONS - MONTREAL", self._fetch()[0]["blob"])

    def test_an_empty_board_is_not_a_crash(self):
        for payload in ({"result": []}, {"result": None}, {}):
            with self.subTest(payload=payload):
                self.assertEqual(self._fetch(payload), [])

    def test_a_remote_flag_prefixes_the_location_once(self):
        bh = self.bh()
        row = dict(self.LIST["result"][0], isRemote=True)
        was, bh.req = bh.req, lambda *a, **k: {"result": [row]}
        try:
            self.assertEqual(bh.fetch_bamboohr("x")[0]["location"],
                             "Remote - Montreal, Quebec")
            row2 = dict(row, location={"city": "Remote", "state": None})
            bh.req = lambda *a, **k: {"result": [row2]}
            self.assertEqual(bh.fetch_bamboohr("x")[0]["location"], "Remote")
        finally:
            bh.req = was

    # -- hydrate supplies the date, and must not disturb the location -------

    DETAIL = {"result": {"jobOpening": {
        "datePosted": "2026-11-20",
        "description": "<p>We run <b>Terraform</b> and Kubernetes</p>",
        "location": {"city": "Montreal", "state": "Quebec",
                     "addressCountry": "Canada"}}}}

    def _hydrated(self, payload=_UNSET):
        bh = self.bh()
        if payload is self._UNSET:
            payload = self.DETAIL
        j = fc.job("bamboohr", "opalrt", "DevOps", "Montreal, Quebec",
                   "u", "", None, "DevOps")
        was, bh.req = bh.req, lambda *a, **k: payload
        try:
            bh.hydrate(j, ("bamboohr", "opalrt", "631"))
        finally:
            bh.req = was
        return j

    def test_hydrate_supplies_the_date_pass_one_could_not(self):
        j = self._hydrated()
        self.assertEqual(j["posted"], "2026-11-20")
        self.assertIsNotNone(j["age"])

    def test_hydrate_adds_the_description_to_the_blob(self):
        self.assertIn("Terraform", self._hydrated()["blob"])

    def test_hydrate_leaves_the_location_alone(self):
        """detail adds addressCountry, but pass 1 already classifies every
        shape on these boards correctly, so re-deriving the geo fields would
        be a moving part that changes nothing."""
        self.assertEqual(self._hydrated()["location"], "Montreal, Quebec")

    def test_a_detail_without_a_date_leaves_age_unknown(self):
        """Unknown must stay unknown rather than becoming 0 days old."""
        j = self._hydrated({"result": {"jobOpening": {"description": "x"}}})
        self.assertEqual(j["posted"], "")
        self.assertIsNone(j["age"])

    def test_a_malformed_detail_is_not_a_crash(self):
        for payload in ({}, {"result": None}, {"result": {"jobOpening": None}}):
            with self.subTest(payload=payload):
                j = self._hydrated(payload)
                self.assertIsNone(j["age"])

    def test_bamboohr_is_wired_with_a_hydrator(self):
        """Without one, every posting is scored on its title and reports no
        age at all - and --max-age could never suppress anything here."""
        self.assertIn("bamboohr", adapters.ADAPTERS)
        self.assertIn("bamboohr", adapters.HYDRATORS)


class TestRuleData(unittest.TestCase):
    """The shipped rules/*.json, checked through the public surface.

    These are the two things in the radar that get tuned, so they moved out of
    job_radar.py and into data. That makes a tuning mistake a data error
    instead of a syntax error in the engine - but only if the data is checked,
    which is what this is for.
    """

    TITLES = os.path.join(HERE, "rules", "titles.json")
    SKILLS = os.path.join(HERE, "rules", "skills.json")

    def test_every_title_rule_compiles(self):
        for rx, tier, fam in jr.TITLE_RULES:
            with self.subTest(rx=rx):
                re.compile(rx)
                self.assertIn(tier, (2, 3, 4))
                self.assertIn(fam, ("devops", "adjacent", "vendor"))

    def test_one_surface_form_belongs_to_one_skill(self):
        """The invariant the 2026-10-22 restructure existed for. Two groups
        claiming a form is how "Kubernetes (K8s)" scored one skill twice, at
        two different weights, inflating 45 of 177 tracker rows."""
        seen = {}
        for canon, _w, forms in jr.SKILL_GROUPS:
            for f in forms:
                with self.subTest(form=f):
                    self.assertNotIn(f, seen,
                                     f"{f!r} is in both {seen.get(f)!r} "
                                     f"and {canon!r}")
                seen[f] = canon
        self.assertEqual(len(seen), len(jr.SKILLS))

    def test_no_skill_group_is_formless(self):
        """'|'.join(()) is '', re.compile('') matches every string, and the
        group would then score on every JD ever read."""
        for canon, w, forms in jr.SKILL_GROUPS:
            with self.subTest(skill=canon):
                self.assertTrue(forms)
                self.assertIn(w, (1, 2, 3, 4))
                self.assertTrue(all(isinstance(f, str) and f for f in forms))

    def test_flat_SKILLS_agrees_with_the_groups(self):
        """hn.py ranks Hacker News comments off the flat dict, so the two
        lanes must not disagree about what a skill is worth."""
        for canon, w, forms in jr.SKILL_GROUPS:
            for f in forms:
                with self.subTest(form=f):
                    self.assertEqual(jr.SKILLS[f], w)

    def test_the_data_files_keep_their_reasoning(self):
        """Every weight here was measured against a real corpus, and the
        measurement is recorded in `_doc` and per-entry `note` fields. A rule
        whose justification has been lost is a rule nobody can safely change,
        so the notes are asserted rather than hoped for."""
        for path, key, floor in ((self.TITLES, "rules", 20),
                                 (self.SKILLS, "groups", 50)):
            with self.subTest(path=os.path.basename(path)), open(path) as f:
                d = json.load(f)
                # _doc and note are arrays of lines, so that a one-line
                # change to a note is a one-line diff rather than a whole
                # re-escaped paragraph
                self.assertGreater(len("\n".join(d["_doc"])), 400)
                self.assertGreaterEqual(len(d[key]), floor)
                notes = [e["note"] for e in d[key] if "note" in e]
                self.assertTrue(notes)
                self.assertTrue(all(isinstance(n, list) for n in notes))
                self.assertTrue(any("section" in e for e in d[key]))

    def test_the_files_are_what_the_module_loaded(self):
        """Catches a hand-edited rules file that was never reloaded, and any
        drift between the data and the tuple shape the engine expects."""
        with open(self.TITLES) as f:
            self.assertEqual(
                [(r["re"], r["tier"], r["family"]) for r in json.load(f)["rules"]],
                [tuple(x) for x in jr.TITLE_RULES])
        with open(self.SKILLS) as f:
            self.assertEqual(
                [(g["skill"], g["weight"], tuple(g["forms"]))
                 for g in json.load(f)["groups"]],
                list(jr.SKILL_GROUPS))


class TestTrackerDuplicates(unittest.TestCase):
    """The tracker duplicate guard.

    Every fixture here is a real row out of applications.md, because the whole
    difficulty of this check is that genuinely separate requisitions look
    exactly like duplicates: TMX's R-6460 and R-6461 share a company, a title,
    a location string and a day. The rule leans on SOURCE to tell them apart,
    so most of these tests are about what must NOT be suppressed.
    """

    @staticmethod
    def _row(num, company, title, loc, source, status="toapply", url=None):
        url = url or "https://example.com/%s" % num
        table = ("| %s | %s | %s | %s | 2026-10-21 | — | 36 | | `%s` | Read |"
                 % (num, company, title, loc[:45], status))
        block = (
            "## %s. %s - %s\n\n"
            "- **Apply:** %s\n"
            "- **Location:** %s - bucket `CA`\n"
            "- **Level:** mid · **Score:** 36 · **ATS:** %s\n"
            "- **Found:** 2026-10-21\n\n---\n" % (num, company, title, url, loc, source))
        return table, block

    def _body(self, rows):
        tables = "\n".join(r[0] for r in rows)
        blocks = "\n".join(r[1] for r in rows)
        return ("| # | Company | Role | Location | Posted | Updated | Score | "
                "| Status | Next |\n|---|---|---|---|---|---|---|---|---|---|\n"
                + tables + "\n\n" + blocks)

    # ---------------------------------------------------------- the target --
    def test_the_deloitte_pair_is_what_this_exists_for(self):
        """Row 387 came from a LinkedIn alert, 518 from the SF feed. One job."""
        body = self._body([self._row(
            387, "Deloitte Canada", "Cloud Engineer, Azure, Deloitte Global "
            "Technology", "Canada", "linkedin.com")])
        rows = jr.parse_tracker_rows(body)
        hit = jr.find_tracker_dupe(
            {"company": "Deloitte Canada",
             "title": "Cloud Engineer, Azure, Deloitte Global Technology",
             "location": "Toronto, ON, CA", "source": "successfactors"}, rows)
        self.assertEqual(hit, 387)

    # ------------------------------------- what must NOT be suppressed -----
    def test_three_tmx_reqs_from_one_board_are_three_jobs(self):
        """R-6460/6461/6462: same board, so two reqs, not one duplicate."""
        body = self._body([
            self._row(278, "TMX Group", "DevOps Analyst",
                      "Montreal - 1190 av. des Canadiens-de-Montreal", "workday")])
        rows = jr.parse_tracker_rows(body)
        for loc in ("Montreal - 1190 av. des Canadiens-de-Montreal",
                    "Toronto - 100 Adelaide St W"):
            self.assertIsNone(jr.find_tracker_dupe(
                {"company": "TMX Group", "title": "DevOps Analyst",
                 "location": loc, "source": "workday"}, rows),
                "same-source repeat at %s was suppressed" % loc)

    def test_scotiabank_two_postal_codes_stay_apart(self):
        """M5H 1H1 and M2H0A1 are two offices and two reqs."""
        self.assertFalse(jr.loc_compatible("Toronto, ON, CA, M5H 1H1",
                                           "Toronto, ON, CA, M2H0A1"))

    def test_different_cities_are_not_duplicates_even_across_sources(self):
        body = self._body([self._row(1, "Shopify", "Site Reliability Engineer",
                                     "Toronto, ON, CA", "greenhouse")])
        rows = jr.parse_tracker_rows(body)
        self.assertIsNone(jr.find_tracker_dupe(
            {"company": "Shopify", "title": "Site Reliability Engineer",
             "location": "Vancouver, BC, CA", "source": "linkedin.com"}, rows))

    def test_a_candidate_missing_company_or_title_never_matches(self):
        """Matching on nothing would suppress everything."""
        body = self._body([self._row(1, "", "", "Toronto, ON, CA", "greenhouse")])
        rows = jr.parse_tracker_rows(body)
        for cand in ({"company": "", "title": "DevOps Engineer"},
                     {"company": "Acme", "title": ""},
                     {"company": "", "title": ""}):
            cand.update(location="Toronto, ON, CA", source="linkedin.com")
            self.assertIsNone(jr.find_tracker_dupe(cand, rows))

    def test_sources_differing_only_in_case_are_the_same_source(self):
        """applications.md carries both "Greenhouse" and "greenhouse". If those
        read as two sources, two reqs off one board look like a duplicate and
        one of them is silently dropped."""
        body = self._body([self._row(1, "Acme", "DevOps Engineer",
                                     "Toronto, ON, CA", "Greenhouse")])
        rows = jr.parse_tracker_rows(body)
        self.assertIsNone(jr.find_tracker_dupe(
            {"company": "Acme", "title": "DevOps Engineer",
             "location": "Toronto, ON, CA", "source": "greenhouse"}, rows))

    # ------------------------------------------- releasing a dead claim ----
    def test_a_rejected_row_releases_its_claim(self):
        row = {"status": "rejected", "url": "https://example.com/1"}
        self.assertFalse(jr.tracker_row_active(row))
        self.assertTrue(jr.tracker_row_active({**row, "status": "toapply"}))

    def test_applied_still_holds_its_claim(self):
        """You already dealt with it; the same job again is still noise."""
        self.assertTrue(jr.tracker_row_active(
            {"status": "applied", "url": "https://example.com/1"}))

    def test_a_dismissed_or_gone_row_releases_its_claim(self):
        row = {"status": "toapply", "url": "https://example.com/1"}
        self.assertFalse(jr.tracker_row_active(row, dismissed={row["url"]}))
        self.assertFalse(jr.tracker_row_active(row, closed={row["url"]}))
        self.assertTrue(jr.tracker_row_active(row, dismissed=set(), closed=set()))

    # ------------------------------------------------------ location folds --
    def test_vague_location_cannot_contradict_a_specific_one(self):
        for vague in ("Canada", "Remote", "", "Multiple Locations"):
            self.assertTrue(jr.loc_compatible(vague, "Toronto, ON, CA"), vague)

    def test_a_postal_code_refines_rather_than_contradicts(self):
        self.assertTrue(jr.loc_compatible("Toronto, ON, CA",
                                          "Toronto, ON, CA, M5H 0A9"))

    def test_dupe_norm_folds_punctuation_case_and_asides(self):
        self.assertEqual(jr.dupe_norm("Sr. DevOps Engineer (Remote)"),
                         "sr devops engineer")
        self.assertEqual(jr.dupe_norm("TMX  Group"), jr.dupe_norm("tmx group"))

    # ------------------------------------------------------------ parsing --
    def test_parse_tracker_rows_reads_both_halves(self):
        body = self._body([self._row(
            7, "Acme Corp", "DevOps Engineer",
            "Toronto, ON, CA, M5H 0A9 - a location longer than the table keeps",
            "greenhouse", status="applied", url="https://x.test/7")])
        (r,) = jr.parse_tracker_rows(body)
        self.assertEqual(r["num"], 7)
        self.assertEqual(r["company"], "Acme Corp")
        self.assertEqual(r["title"], "DevOps Engineer")
        self.assertEqual(r["status"], "applied")       # backticks stripped
        self.assertEqual(r["source"], "greenhouse")
        self.assertEqual(r["url"], "https://x.test/7")
        # The block's location survives in full; the table's is truncated.
        self.assertIn("longer than the table keeps", r["location"])

    # ------------------------------------------------------- end to end ----
    def _job(self, **kw):
        j = {"score": 30, "url": "https://example.com/j", "company": "Acme",
             "title": "DevOps Engineer", "location": "Toronto, ON, CA",
             "bucket": "CA", "level": "mid", "source": "greenhouse",
             "kw": ["linux"], "family": "devops", "age": 0,
             "posted": "2026-10-28", "updated": ""}
        j.update(kw)
        return j

    def test_append_suppresses_a_cross_source_duplicate_and_reports_it(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.md")
            n, _, dup = jr.append_to_tracker([self._job()], p, 10)
            self.assertEqual((n, dup), (1, []))
            n, _, dup = jr.append_to_tracker(
                [self._job(url="https://other.test/j", source="linkedin.com",
                           location="Canada")], p, 10)
            self.assertEqual(n, 0)
            self.assertEqual(len(dup), 1)
            self.assertEqual(dup[0][1], 1)      # matched row #1
            with open(p) as f:
                self.assertEqual(f.read().count("## 1."), 1)

    def test_append_keeps_a_same_source_repeat(self):
        """The TMX case, end to end: it must still get its own row."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.md")
            jr.append_to_tracker([self._job()], p, 10)
            n, _, dup = jr.append_to_tracker(
                [self._job(url="https://example.com/j2")], p, 10)
            self.assertEqual((n, dup), (1, []))

    def test_one_batch_carrying_both_copies_keeps_the_better_score(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.md")
            n, _, dup = jr.append_to_tracker([
                self._job(score=14, url="https://li.test/j",
                          source="linkedin.com", location="Canada"),
                self._job(score=36, url="https://ats.test/j"),
            ], p, 10)
            self.assertEqual(n, 1)
            self.assertEqual(len(dup), 1)
            with open(p) as f:
                body = f.read()
            self.assertIn("https://ats.test/j", body)
            self.assertNotIn("https://li.test/j", body)

    def test_an_unrelated_job_is_never_suppressed(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.md")
            jr.append_to_tracker([self._job()], p, 10)
            n, _, dup = jr.append_to_tracker(
                [self._job(url="https://other.test/k", source="linkedin.com",
                           title="Platform Engineer")], p, 10)
            self.assertEqual((n, dup), (1, []))


class TestAgeFromHydrate(unittest.TestCase):
    """--max-age could not see a posting whose date only arrives in pass 2."""

    def _hyd(self, j, sets):
        was = dict(adapters.HYDRATORS)
        adapters.HYDRATORS["faketest"] = lambda job, kind: job.update(sets)
        try:
            return jr.hydrate(j)
        finally:
            adapters.HYDRATORS.clear()
            adapters.HYDRATORS.update(was)

    def test_age_is_derived_when_hydrate_supplies_the_date(self):
        j = self._hyd({"hyd": ("faketest", ""), "age": None, "location": "Toronto"},
                      {"posted": "2026-01-01"})
        self.assertIsNotNone(j["age"])
        self.assertGreater(j["age"], 200)      # 2026-01-01 is long past

    def test_an_age_from_pass_1_is_not_overwritten(self):
        """The listing's own number wins. Only a MISSING age is filled, so a
        hydrate that reports a different date cannot silently re-age a row."""
        j = self._hyd({"hyd": ("faketest", ""), "age": 3, "location": "Toronto"},
                      {"posted": "2026-01-01"})
        self.assertEqual(j["age"], 3)

    def test_no_date_anywhere_leaves_age_unknown(self):
        """Unknown is not old: an undated posting must still pass the cap, or
        every board that omits the field would be discarded wholesale."""
        j = self._hyd({"hyd": ("faketest", ""), "age": None, "location": "Toronto"},
                      {"blob": "x"})
        self.assertIsNone(j["age"])


class TestPurgeAge(unittest.TestCase):
    pe = None

    @classmethod
    def setUpClass(cls):
        cls.pe = _mod("pe", "purge_expired.py")

    def test_posted_wins_and_found_is_the_fallback(self):
        """25 of 110 tracker rows carry `Posted: ?` - an ATS that omits the
        date, and every mail-sourced row - and some of those were found the
        same morning. Reading Posted alone cannot tell them apart."""
        t = datetime(2026, 10, 28, tzinfo=timezone.utc).date()
        self.assertEqual(
            self.pe.age_days({"posted": "2026-10-01", "found": "2026-10-27"}, t), 27)
        self.assertEqual(
            self.pe.age_days({"posted": "?", "found": "2026-10-27"}, t), 1)
        self.assertEqual(
            self.pe.age_days({"posted": "", "found": ""}, t), None)

    def test_found_under_states_age_which_is_the_safe_direction(self):
        """A req found on the 27th may have been posted weeks earlier, so the
        fallback can only make a row look YOUNGER than it is - it keeps a row
        too long rather than deleting one too early."""
        t = datetime(2026, 10, 28, tzinfo=timezone.utc).date()
        self.assertLess(self.pe.age_days({"posted": "?", "found": "2026-10-27"}, t),
                        self.pe.age_days({"posted": "2026-09-01",
                                          "found": "2026-10-27"}, t))


class TestGoldenMaster(unittest.TestCase):
    """259 real postings, with the verdict the code gives today.

    The hand-written cases above cover what someone thought to write down.
    This covers what nobody did: it is stratified over every (bucket, tier)
    combination present in a 56,524-posting snapshot, so each path through
    classify_location and title_match is exercised by real input rather than
    invented input.

    Its purpose is drift detection during a refactor, not correctness - it
    asserts only that behaviour has not CHANGED. If a change here is
    deliberate, regenerate the file and the diff becomes the record of
    exactly which postings the change moved, which is the review you want.
    """

    GOLDEN = os.path.join(HERE, "testdata_golden.jsonl")

    def test_no_drift(self):
        self.assertTrue(os.path.exists(self.GOLDEN),
                        "testdata_golden.jsonl is missing - regenerate it")
        drift = []
        n = 0
        with open(self.GOLDEN) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                n += 1
                c = json.loads(line)
                tier, fam = jr.title_match(c["title"], c["company"])
                bucket, keep = jr.classify_location(c["location"])
                got = (tier, fam, bucket, keep, jr.level_of(c["title"]))
                want = (c["tier"], c["family"], c["bucket"], c["keep"],
                        c["level"])
                if got != want:
                    drift.append(
                        f"\n  {c['title'][:48]!r} @ {c['location'][:28]!r}"
                        f"\n    was {want}\n    now {got}")
        self.assertEqual(n, 259, "golden file changed size unexpectedly")
        self.assertFalse(drift,
                         f"{len(drift)} of {n} cases changed verdict:"
                         + "".join(drift[:10]))


class TestNearMiss(unittest.TestCase):
    """The near-miss detector decides what a HUMAN reviews, nothing else.

    Its failure modes are asymmetric and both matter. Too loose and the review
    list fills with payroll and GTM roles and stops being read at all - that is
    what killed the first version, which flagged 146 of 2,884 rejects. Too
    tight and it hides the gaps it exists to find. The cases below are real
    titles from a 2,958-title sample of six live boards.
    """

    # "Network Deployment Engineer" and "Senior Network Engineer" were here
    # until 2026-10-29. They are genuine gaps in titles.json and they are
    # deliberately NOT wanted - networking was ruled out as a specialism, so
    # they belong in TestNearMissNetworkExcluded instead. Left recorded here
    # rather than silently dropped: they are the reason that class exists.
    # "Infrastructure Operations Analyst" was here until 2026-10-31. It is
    # not a miss any more: the support-analyst veto group drops it BY
    # DECISION, same treatment as the networking titles above. Recorded here
    # rather than deleted, because if that group is ever narrowed this is a
    # real near-miss again.
    REAL_MISSES = [
        "Capacity Engineer",
        "Sr Platform Monitoring Engineer",
        "DCSC Automation Specialist",
        "Data Center Infrastructure Management (DCIM) Administrator",
        "Cloud Security Engineer",
        "Technical Operations Engineer",
    ]

    # Every one of these is tier 0 in a real sweep and SHOULD stay unflagged.
    NOT_INFRA = [
        # "operations" is overwhelmingly a business word
        "Fraud Operations Analyst",
        "Marketing Operations Manager",
        "People Operations Specialist",
        "GTM Strategy & Operations Analyst",
        "Legal Operations Manager",
        "Recruiting Operations Program Manager",
        "Credit Risk Operations Associate",
        # ...and so are "systems", "cloud" and "pipeline"
        "Business Systems Architect (Tax)",
        "FP&A Analyst, Cloud Finance",
        "Account Executive, Product Sales (Data Pipeline)",
        # product engineering: `platform` names the product, not the job
        "Senior Software Engineer, Backend (Card Loan Platform)",
        "Frontend Engineer, UI Platform",
        "Full Stack Engineer, Web Presence and Platform",
        "Machine Learning Engineer, Growth Platform",
        "Engineering Manager, Serverless Compute Platform",
        "Software Engineer II, Backend (Online Storage)",
    ]

    def test_flags_the_titles_the_rules_actually_miss(self):
        for t in self.REAL_MISSES:
            with self.subTest(t):
                self.assertEqual(jr.title_match(t, "acme")[0], 0,
                                 "precondition: this title is tier 0 today. If "
                                 "a rule now covers it, move it out of this list")
                self.assertTrue(jr.near_miss(t))

    def test_does_not_flag_business_or_product_engineering_roles(self):
        for t in self.NOT_INFRA:
            with self.subTest(t):
                self.assertFalse(jr.near_miss(t))

    def test_needs_both_a_technical_token_and_an_engineering_head(self):
        # a technical token with no engineering head noun
        self.assertFalse(jr.near_miss("Director of Cloud"))
        self.assertFalse(jr.near_miss("Kubernetes"))
        # an engineering head noun with no technical token
        self.assertFalse(jr.near_miss("Mechanical Engineer"))
        self.assertFalse(jr.near_miss("Quality Analyst"))
        # both
        self.assertTrue(jr.near_miss("Kubernetes Operations Specialist"))

    def test_empty_and_none_are_safe(self):
        self.assertFalse(jr.near_miss(""))
        self.assertFalse(jr.near_miss(None))

    def test_it_is_diagnostics_only_and_changes_no_verdict(self):
        """near_miss must never be able to alter tier, family or level.

        The whole feature is safe only because it is read nowhere in the
        decision path. If this ever fails, the review log has started
        influencing what gets notified.
        """
        for t in self.REAL_MISSES + self.NOT_INFRA:
            before = (jr.title_match(t, "acme"), jr.level_of(t))
            jr.near_miss(t)
            self.assertEqual((jr.title_match(t, "acme"), jr.level_of(t)), before)


class TestNearMissTable(unittest.TestCase):
    """The log writes to its own table and dedupes across sweeps."""

    def test_db_creates_the_table_and_insert_or_ignore_dedupes(self):
        import sqlite3
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.sqlite3")
            real = jr.DB
            try:
                jr.DB = path
                c = jr.db()
                names = {r[0] for r in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn("nearmiss", names)
                row = ("u1", "Capacity Engineer", "acme", "Toronto, ON", "t0")
                for _ in range(3):      # a full sweep re-rejects it every run
                    c.execute("INSERT OR IGNORE INTO nearmiss VALUES(?,?,?,?,?)",
                              row)
                c.commit()
                self.assertEqual(
                    c.execute("SELECT COUNT(*) FROM nearmiss").fetchone()[0], 1)
                # first_seen keeps the FIRST sighting, not the latest
                c.execute("INSERT OR IGNORE INTO nearmiss VALUES(?,?,?,?,?)",
                          ("u1", "Capacity Engineer", "acme", "Toronto, ON", "t9"))
                c.commit()
                self.assertEqual(
                    c.execute("SELECT first_seen FROM nearmiss").fetchone()[0],
                    "t0")
                c.close()
            finally:
                jr.DB = real



class TestNearMissSweep(unittest.TestCase):
    """End-to-end: does a full sweep actually log near-misses, and does it
    still do everything it did before?

    selftest's one-board sweep cannot cover this. It passes `--targets` a
    temporary file, so `a.targets == TARGETS` is False and the near-miss path
    is switched off - correct behaviour, and useless as a test. This runs the
    real main() in-process, so there is no network and no shared state.

    The fake platform is registered by MUTATING adapters.ADAPTERS, not by
    replacing job_radar's own reference to it. Two reasons, and the second is
    the real one: `from adapters import ADAPTERS` binds the same dict object,
    so an inserted key is visible to job_radar immediately; and ADAPTERS is a
    declared name on the adapters package, where job_radar does not re-export
    it. Reaching for jr.ADAPTERS passes the test and fails the module-boundary
    check, which is the check telling the truth - job_radar re-exporting the
    adapter registry would let any caller depend on the registry through the
    wrong module. Same seam TestAgeFromHydrate uses for HYDRATORS.
    """

    def _run(self, jobs, argv_targets=None, extra=()):
        import contextlib
        import io
        import sqlite3
        d = tempfile.mkdtemp()
        tpath = os.path.join(d, "targets.json")
        with open(tpath, "w") as fh:
            json.dump({"fake": ["board"], "devops_vendors": []}, fh)
        if argv_targets == "other":
            argv_targets = os.path.join(d, "fast.json")
            with open(argv_targets, "w") as fh:
                json.dump({"fake": ["board"], "devops_vendors": []}, fh)
        dbp = os.path.join(d, "t.sqlite3")
        keep = (jr.DB, jr.TARGETS, sys.argv)
        adapters.ADAPTERS["fake"] = lambda tok: list(jobs)
        try:
            jr.DB, jr.TARGETS = dbp, tpath
            sys.argv = ["job_radar.py", "--targets", argv_targets or tpath,
                        "--all", "--min-score", "0", *extra]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                jr.main()
            c = sqlite3.connect(dbp)
            near = {r[0] for r in c.execute("SELECT url FROM nearmiss")}
            seen = {r[0] for r in c.execute("SELECT url FROM seen")}
            c.close()
            return buf.getvalue(), near, seen
        finally:
            adapters.ADAPTERS.pop("fake", None)
            jr.DB, jr.TARGETS, sys.argv = keep

    def test_logs_the_near_miss_and_nothing_else(self):
        J = fc.job
        jobs = [
            # a real match: must be claimed, must NOT appear in nearmiss
            J("fake", "Acme", "DevOps Engineer", "Toronto, ON",
              "u-match", age=1),
            # tier 0, infra-shaped, Canadian, fresh -> the whole point
            J("fake", "Acme", "Capacity Engineer", "Toronto, ON",
              "u-near", age=1),
            # tier 0 but a business role -> must stay out of the log
            J("fake", "Acme", "Fraud Operations Analyst", "Toronto, ON",
              "u-biz", age=1),
            # infra-shaped and tier 0, but NOT Canada. Location is tested
            # before the title gate, so this must never reach the log - that
            # ordering is what keeps the table small.
            J("fake", "Acme", "Capacity Engineer", "Austin, TX",
              "u-us", age=1),
            # infra-shaped, Canadian, but far past --max-age
            J("fake", "Acme", "Capacity Engineer", "Toronto, ON",
              "u-stale", age=999),
            # infra-shaped, Canadian, fresh, but an exec title the sweep
            # would have excluded anyway via --level
            J("fake", "Acme", "Director of Capacity Engineering",
              "Toronto, ON", "u-exec", age=1),
        ]
        out, near, seen = self._run(jobs)
        self.assertEqual(near, {"u-near"},
                         "the log must hold exactly the eligible infra reject")
        self.assertIn("u-match", seen, "the real match must still be claimed")
        self.assertNotIn("u-near", seen,
                         "a near-miss must never be claimed or notified")
        self.assertIn("1 near-miss titles logged", out,
                      "the footer must report the count")

    def test_the_location_log_fills_from_the_other_gate(self):
        """Mirror of the title log, and gated the opposite way.

        A row here must have PASSED the title, level and age tests and failed
        only on geography. Without the title test the log would fill with
        Fraud Operations Analysts in Toronto, which says nothing about the
        location rules.
        """
        import sqlite3
        J = fc.job
        jobs = [
            # good title, Canada named unambiguously, but ", NY" trips the
            # foreign veto and canadian_option cannot split a comma list.
            # This is the real miss the detector was built from.
            J("fake", "Acme", "DevOps Engineer", "SEA, SF, NY, Toronto",
              "u-locmiss", age=1),
            # dropped on location, but the title is tier 0 anyway -> not a
            # location near-miss, it says nothing about the geography rules
            J("fake", "Acme", "Fraud Operations Analyst", "SEA, SF, NY, Toronto",
              "u-badtitle", age=1),
            # dropped on location with no unambiguous Canadian marker. The
            # ambiguous-city list is why: bare "London" is not evidence.
            J("fake", "Acme", "DevOps Engineer", "London, United Kingdom",
              "u-uk", age=1),
            J("fake", "Acme", "DevOps Engineer", "London", "u-london", age=1),
            # kept outright, so it is in neither log
            J("fake", "Acme", "DevOps Engineer", "Toronto, ON", "u-ok", age=1),
        ]
        d = tempfile.mkdtemp()
        tpath = os.path.join(d, "targets.json")
        with open(tpath, "w") as fh:
            json.dump({"fake": ["board"], "devops_vendors": []}, fh)
        dbp = os.path.join(d, "t.sqlite3")
        keep = (jr.DB, jr.TARGETS, sys.argv)
        adapters.ADAPTERS["fake"] = lambda tok: list(jobs)
        try:
            import contextlib
            import io
            jr.DB, jr.TARGETS = dbp, tpath
            sys.argv = ["job_radar.py", "--targets", tpath, "--all",
                        "--min-score", "0"]
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                jr.main()
            c = sqlite3.connect(dbp)
            loc = {r[0]: r[1] for r in
                   c.execute("SELECT url, bucket FROM nearmiss_loc")}
            seen = {r[0] for r in c.execute("SELECT url FROM seen")}
            c.close()
        finally:
            adapters.ADAPTERS.pop("fake", None)
            jr.DB, jr.TARGETS, sys.argv = keep
        self.assertEqual(set(loc), {"u-locmiss"},
                         "only the eligible, unambiguously-Canadian drop")
        self.assertEqual(loc["u-locmiss"], "OTHER",
                         "the bucket it was given is recorded, for the fix")
        self.assertIn("u-ok", seen, "the kept posting is still claimed")
        self.assertNotIn("u-locmiss", seen,
                         "a near-miss is never claimed or notified")
        self.assertIn("1 near-miss locations logged", buf.getvalue())

    def test_the_fast_lane_logs_nothing(self):
        """Any --targets other than the default switches collection off.

        The fast lane runs 156 times a day over the same 100 boards. Letting
        it log would add 156x the write volume for rows the daily sweep
        already holds.
        """
        J = fc.job
        jobs = [J("fake", "Acme", "Capacity Engineer", "Toronto, ON",
                  "u-near", age=1)]
        out, near, seen = self._run(jobs, argv_targets="other")
        self.assertEqual(near, set())
        self.assertNotIn("near-miss", out)

    def test_no_claim_still_logs(self):
        """The weekly fast.json rebuild is a full sweep with --no-claim.

        --no-claim suppresses notify and track, which are decisions. The
        near-miss log is not a decision, so it still fills - and that run
        reads every board, which makes it the best sample of the week.
        """
        J = fc.job
        jobs = [J("fake", "Acme", "Capacity Engineer", "Toronto, ON",
                  "u-near", age=1),
                J("fake", "Acme", "DevOps Engineer", "Toronto, ON",
                  "u-match", age=1)]
        out, near, seen = self._run(jobs, extra=["--no-claim"])
        self.assertEqual(near, {"u-near"})
        self.assertEqual(seen, set(), "--no-claim must claim nothing")


class TestNearMissLocation(unittest.TestCase):
    """The location gate's own review log.

    This detector's whole value is the choice of marker. A first version
    flagged any Canada-ish word and caught 115 of 2,724 real drops at about 2%
    precision - `London, United Kingdom` 55 times, bare `London` 31, Dublin
    variants, every one correctly dropped. The ambiguous-city list is exactly
    the set of names that cannot carry this alone, so only the unambiguous
    markers count. On the same 2,724 drops the final version flags 2, and both
    are real misses.
    """

    # Real strings. Both of these are dropped today and should not be: ", NY"
    # trips the foreign veto, and canadian_option cannot split a comma list.
    REAL_MISSES = ["SEA, SF, NY, Toronto", "Toronto, NY, SEA, SF"]
    # Dropped and correctly so. These are why the ambiguous list is excluded.
    CORRECTLY_DROPPED = [
        "London, United Kingdom", "London", "Dublin, London",
        "London OR Dublin", "London, United Kingdom; Paris, France",
        "Dublin, London, Paris, Berlin, Stockholm", "London, UK",
        "Austin, TX", "Paris, France", "Bengaluru, India", "",
    ]

    def test_flags_the_real_misses(self):
        for l in self.REAL_MISSES:
            with self.subTest(l):
                self.assertFalse(jr.classify_location(l)[1],
                                 "precondition: this location is dropped today")
                self.assertTrue(jr.near_miss_location(l))

    def test_does_not_flag_ambiguous_cities_abroad(self):
        for l in self.CORRECTLY_DROPPED:
            with self.subTest(l):
                self.assertFalse(jr.near_miss_location(l))

    def test_unambiguous_markers_only(self):
        # safe city, real region name, bare province code after a comma
        self.assertTrue(jr.near_miss_location("Mississauga"))
        self.assertTrue(jr.near_miss_location("Remote (Alberta)"))
        self.assertTrue(jr.near_miss_location("somewhere, ON"))
        # an ambiguous city with no qualifier is not a marker
        self.assertFalse(jr.near_miss_location("Windsor"))
        self.assertFalse(jr.near_miss_location("Victoria"))
        self.assertFalse(jr.near_miss_location(None))

    def test_it_changes_no_verdict(self):
        for l in self.REAL_MISSES + self.CORRECTLY_DROPPED:
            before = jr.classify_location(l)
            jr.near_miss_location(l)
            self.assertEqual(jr.classify_location(l), before)


class TestNearMissNetworkExcluded(unittest.TestCase):
    """Networking is a different specialism, excluded by request 2026-10-29.

    These titles were never tracked - all tier 0 - but the review log surfaced
    31 of them in its first sweep, 21% of a list whose only value is being
    short enough to read. The exclusion is by SUBJECT: dropped when networking
    is what the job is, kept when a strong devops token earns it a place.
    """

    NETWORK = [
        "Network Engineer", "Senior Network Engineer", "Network Administrator",
        "Network Analyst", "Network Automation Specialist",
        "Senior Network Security Administrator", "DDI Network Engineer",
        "Assistant Network Management Engineer", "Sr. Network Mgmt Engineer",
        "Senior Network Monitoring Engineer",
        "Senior Routing Engine Developer (CX Platform)",
        "Specialist - Systems and Network Administration",
    ]

    def test_network_titles_stay_out_of_the_log(self):
        for t in self.NETWORK:
            with self.subTest(t):
                self.assertFalse(jr.near_miss(t))

    def test_a_strong_devops_token_still_earns_a_place(self):
        # Each needs a strong token AND an engineering head noun - the
        # detector's two standing conditions still apply. "SRE, Network
        # Reliability" was tried here and fails correctly: `reliability` is
        # not a head noun, so nothing is being done by this rescue at all.
        for t in ("Kubernetes Network Engineer",
                  "DevOps Network Automation Specialist",
                  "SRE Network Platform Engineer"):
            with self.subTest(t):
                self.assertTrue(jr.near_miss(t))

    def test_cloud_and_platform_are_deliberately_not_strong_enough(self):
        """`platform` alone rescued telecom product-dev titles."""
        self.assertFalse(jr.near_miss("Senior Routing Engine Developer (CX Platform)"))
        self.assertFalse(jr.near_miss("Cloud Network Engineer"))

    def test_the_exclusion_does_not_leak_into_the_pipeline(self):
        """Excluding from the LOG must not change what the sweep tracks.

        These titles were already tier 0, and that is the only reason the
        exclusion is safe. If a rule is ever added that makes one of them
        tier > 0, this test fails and says so.
        """
        for t in self.NETWORK:
            self.assertEqual(jr.title_match(t, "acme")[0], 0, t)



class TestSweepCounters(unittest.TestCase):
    """shortlist and hydrated - the pass-2 request cost, which was unmeasured.

    `boards` counts pass-1 fetch tasks and `scanned` counts what they
    returned; between `scanned` and `matched` the sweep reported nothing, so
    the second request per finalist was invisible. For the fast lane that is
    520 list requests a run against an unknown number of detail requests, 156
    times a day.
    """

    def test_will_hydrate_matches_what_hydrate_actually_does(self):
        """One predicate, read by both, so the count cannot drift."""
        real = dict(adapters.HYDRATORS)
        try:
            adapters.HYDRATORS.clear()
            adapters.HYDRATORS["fakeplat"] = lambda j, kind: None
            # has hyd, platform is registered -> costs a request
            self.assertTrue(jr.will_hydrate({"hyd": ("fakeplat", "x")}))
            # has hyd, platform not registered -> costs nothing
            self.assertFalse(jr.will_hydrate({"hyd": ("missing", "x")}))
            # no hyd at all - lever, workable, rippling and the rest
            self.assertFalse(jr.will_hydrate({}))
            self.assertFalse(jr.will_hydrate({"hyd": None}))
        finally:
            adapters.HYDRATORS.clear()
            adapters.HYDRATORS.update(real)

    def test_the_footer_reports_both_and_hydrated_never_exceeds_shortlist(self):
        import contextlib
        import io
        J = fc.job
        # three shortlist members; only the two carrying a registered `hyd`
        # may count as a pass-2 request
        jobs = [
            J("fake", "Acme", "DevOps Engineer", "Toronto, ON", "u1", age=1,
              hyd=("fakeplat", "a")),
            J("fake", "Acme", "SRE", "Toronto, ON", "u2", age=1,
              hyd=("fakeplat", "b")),
            J("fake", "Acme", "Platform Engineer", "Toronto, ON", "u3", age=1),
        ]
        d = tempfile.mkdtemp()
        tpath = os.path.join(d, "targets.json")
        with open(tpath, "w") as fh:
            json.dump({"fake": ["board"], "devops_vendors": []}, fh)
        keep = (jr.DB, jr.TARGETS, sys.argv)
        real = dict(adapters.HYDRATORS)
        adapters.ADAPTERS["fake"] = lambda tok: list(jobs)
        adapters.HYDRATORS["fakeplat"] = lambda j, kind: None
        try:
            jr.DB, jr.TARGETS = os.path.join(d, "t.sqlite3"), tpath
            sys.argv = ["job_radar.py", "--targets", tpath, "--all",
                        "--min-score", "0"]
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                jr.main()
            out = buf.getvalue()
        finally:
            adapters.ADAPTERS.pop("fake", None)
            adapters.HYDRATORS.clear()
            adapters.HYDRATORS.update(real)
            jr.DB, jr.TARGETS, sys.argv = keep
        self.assertIn("3 shortlisted", out)
        self.assertIn("2 hydrated", out)
        return out

    def test_cronwrap_can_parse_the_footer_this_sweep_writes(self):
        """The two halves have to agree, and once did not.

        cronwrap.sh extracts its metrics with regexes embedded in a heredoc,
        and the comment there records an anchored pattern that silently read
        one lane and not the other. So rather than restate the patterns, read
        them out of the shell script and apply them to a footer main() really
        produced.
        """
        out = self.test_the_footer_reports_both_and_hydrated_never_exceeds_shortlist()
        with open(os.path.join(jr.HERE, "cronwrap.sh")) as fh:
            wrap = fh.read()
        for key, want in (("shortlist", 3), ("hydrated", 2)):
            m = re.search(r'\("%s",\s*r"([^"]+)"\)' % key, wrap)
            self.assertIsNotNone(
                m, f"cronwrap.sh has no extractor for {key} - the event "
                   f"record would silently lack it")
            got = re.search(m.group(1), out)
            self.assertIsNotNone(got, f"{key} pattern {m.group(1)!r} does not "
                                      f"match the footer main() wrote")
            self.assertEqual(int(got.group(1)), want)

    def test_the_core_metrics_regex_still_matches(self):
        """Appending to the footer must not break the fields cronwrap already
        reads, nor fast.sh's grep that decides what reaches the log."""
        out = self.test_the_footer_reports_both_and_hydrated_never_exceeds_shortlist()
        line = [l for l in out.splitlines() if "scanned" in l][0]
        self.assertIsNotNone(re.search(
            r"_(\d+) shown · (\d+) matched · (\d+) scanned · (\d+) boards",
            line))
        self.assertIsNotNone(re.match(r"^_.*scanned", line),
                             "fast.sh greps ^_.*scanned to keep the summary")



class TestVendorSalesEngineer(unittest.TestCase):
    """`sales` left the vendor rule on 2026-10-29, and why matters.

    The whole vendor family - nine rules, 85 registered vendor names - had
    produced exactly ONE tracked row in the tool's lifetime, measured against
    all 80 rows in the tracker: a Fivetran "Sales Engineer, Enterprise". Every
    other vendor rule had produced zero.

    The mechanism is the part to remember when adding any future vendor rule.
    A vendor title reaches --notify-min-score on its TITLE ALONE, with no
    technical evidence at all, because tier 3 x 3 = 9 plus the +4 vendor bonus
    plus +2 for mid level is exactly 15. The Fivetran req mentioned Terraform
    and Kubernetes, which took it from 15 to 23 - that made the alert loud, it
    did not cause it.
    """

    def _vendor(self):
        jr.VENDORS.add("fivetran")

    def test_sales_engineer_at_a_vendor_is_now_invisible(self):
        self._vendor()
        for t in ("Sales Engineer, Enterprise",
                  "Senior Sales Engineer, Enterprise",
                  "Ubuntu Sales Engineer (Entry-Level)"):
            with self.subTest(t):
                self.assertEqual(jr.title_match(t, "fivetran"), (0, None))

    def test_solutions_and_field_engineer_are_deliberately_kept(self):
        """Hands-on pre-sales rather than a quota-carrying track, and both
        have produced zero rows - so keeping them costs nothing measured."""
        self._vendor()
        for t in ("Solutions Engineer", "Solution Engineer", "Field Engineer"):
            with self.subTest(t):
                self.assertEqual(jr.title_match(t, "fivetran"), (3, "vendor"))

    def test_the_support_path_this_family_exists_for_is_untouched(self):
        self._vendor()
        for t, tier in (("Support Engineer", 4),
                        ("Technical Support Engineer", 4),
                        ("Customer Success Engineer", 4),
                        ("Escalation Engineer", 4),
                        ("Implementation Engineer", 3),
                        ("Technical Account Manager", 3)):
            with self.subTest(t):
                self.assertEqual(jr.title_match(t, "fivetran"), (tier, "vendor"))

    def test_a_vendor_title_still_reaches_notify_on_its_title_alone(self):
        """Not a regression - a property of the design, pinned so the next
        person adding a vendor rule sees the cost in a failing diff."""
        self._vendor()
        tier, fam = jr.title_match("Solutions Engineer", "fivetran")
        bare, _, _ = jr.score("Solutions Engineer", "fivetran", tier, fam, "")
        self.assertGreaterEqual(bare, 15,
                                "a vendor title scores >= the notify threshold "
                                "with an EMPTY job description")

    def test_vendor_rules_only_fire_at_a_registered_vendor(self):
        for t in ("Sales Engineer, Enterprise", "Solutions Engineer",
                  "Support Engineer"):
            with self.subTest(t):
                self.assertEqual(
                    jr.title_match(t, "some-canadian-bank"), (0, None))

    def test_sales_engineer_does_not_land_in_the_near_miss_log_either(self):
        """It is not a gap to review - it is a decision. NEAR_BIZ holds
        `sales`, so the review list does not re-surface it every sweep."""
        for t in ("Sales Engineer, Enterprise", "Senior Sales Engineer"):
            with self.subTest(t):
                self.assertFalse(jr.near_miss(t))



class TestSeenSkip(unittest.TestCase):
    """Skipping pass 2 for postings already in `seen`.

    `show` is `hits if a.all else fresh`, and `fresh` is only what the atomic
    claim actually inserted, so a posting already in `seen` had its
    description fetched and its score computed for nothing. Measured on
    2026-10-29: 91 fast runs, ~18,900 descriptions, 7 new postings.

    The only thing that really has to be proved is that the sweep's OUTPUT is
    unchanged - this is an optimisation, and an optimisation that alters what
    reaches the phone is a bug.
    """

    def _sweep(self, d, jobs, calls, extra=(), no_filter=False):
        """One in-process sweep against a persistent temp database."""
        import contextlib
        import io
        tpath = os.path.join(d, "targets.json")
        with open(tpath, "w") as fh:
            json.dump({"fake": ["board"], "devops_vendors": []}, fh)
        keep = (jr.DB, jr.TARGETS, sys.argv, jr.claimed_urls)
        realh = dict(adapters.HYDRATORS)
        adapters.ADAPTERS["fake"] = lambda tok: [dict(j) for j in jobs]

        def counting(j, kind):
            calls.append(j["url"])
        adapters.HYDRATORS["fakeplat"] = counting
        try:
            jr.DB, jr.TARGETS = os.path.join(d, "t.sqlite3"), tpath
            if no_filter:
                jr.claimed_urls = lambda: set()      # filter made inert
            sys.argv = ["job_radar.py", "--targets", tpath,
                        "--min-score", "0", *extra]
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                jr.main()
            return buf.getvalue()
        finally:
            adapters.ADAPTERS.pop("fake", None)
            adapters.HYDRATORS.clear(); adapters.HYDRATORS.update(realh)
            jr.DB, jr.TARGETS, sys.argv, jr.claimed_urls = keep

    @staticmethod
    def _urls(out):
        return set(re.findall(r"^- (https?://\S+)", out, re.M))

    def _jobs(self):
        J = fc.job
        return [J("fake", "Acme", "DevOps Engineer", "Toronto, ON",
                  f"https://x/{i}", age=1, hyd=("fakeplat", i))
                for i in range(6)]

    def test_the_second_run_skips_everything_it_already_claimed(self):
        d = tempfile.mkdtemp()
        jobs = self._jobs()
        first, second = [], []
        out1 = self._sweep(d, jobs, first)
        out2 = self._sweep(d, jobs, second)
        self.assertEqual(len(first), 6, "run 1 must hydrate the whole shortlist")
        self.assertEqual(second, [], "run 2 must hydrate nothing")
        self.assertEqual(self._urls(out1), {f"https://x/{i}" for i in range(6)})
        self.assertEqual(self._urls(out2), set(), "nothing is new on run 2")
        self.assertIn("6 recurring", out2)

    def test_the_output_is_identical_with_the_filter_inert(self):
        """The whole point. Same postings shown, far fewer requests.

        Compared against jr.claimed_urls stubbed to an empty set, which
        disables the skip and changes nothing else - rather than against
        --all, which reports every match instead of the new ones and so is
        not a control.
        """
        jobs = self._jobs()
        d1, d2 = tempfile.mkdtemp(), tempfile.mkdtemp()
        on, off = [], []
        self._sweep(d1, jobs, on)                      # seed
        self._sweep(d2, jobs, off, no_filter=True)      # seed
        out_on = self._sweep(d1, jobs, on)
        out_off = self._sweep(d2, jobs, off, no_filter=True)
        self.assertEqual(self._urls(out_on), self._urls(out_off),
                         "the skip must not change what is shown")
        self.assertEqual(len(on), 6, "6 on the seed run, 0 on the second")
        self.assertEqual(len(off), 12, "no skip: the second run re-hydrates")

    def test_all_mode_is_excluded(self):
        """--all reports every match, so it needs every score. That is the
        weekly fast.json rebuild, and the one lane this cannot help."""
        d = tempfile.mkdtemp()
        jobs = self._jobs()
        first, second = [], []
        self._sweep(d, jobs, first)
        out = self._sweep(d, jobs, second, extra=["--all"])
        self.assertEqual(len(second), 6, "--all must still hydrate everything")
        self.assertNotIn("recurring", out)

    def test_claimed_urls_fails_to_the_safe_side(self):
        """An empty set skips nothing, so a failed read costs requests and
        never correctness."""
        keep = jr.DB
        try:
            jr.DB = os.path.join(tempfile.mkdtemp(), "does-not-exist.sqlite3")
            self.assertEqual(jr.claimed_urls(), set())
            # a database with no `seen` table - the fresh-install state
            import sqlite3
            p = os.path.join(tempfile.mkdtemp(), "empty.sqlite3")
            sqlite3.connect(p).close()
            jr.DB = p
            self.assertEqual(jr.claimed_urls(), set())
        finally:
            jr.DB = keep

    def test_cronwrap_reads_the_recurring_count(self):
        d = tempfile.mkdtemp()
        jobs = self._jobs()
        self._sweep(d, jobs, [])
        out = self._sweep(d, jobs, [])
        with open(os.path.join(jr.HERE, "cronwrap.sh")) as fh:
            wrap = fh.read()
        m = re.search(r'\("recurring",\s*r"([^"]+)"\)', wrap)
        self.assertIsNotNone(m, "cronwrap.sh has no extractor for recurring")
        got = re.search(m.group(1), out)
        self.assertIsNotNone(got)
        self.assertEqual(int(got.group(1)), 6)

    def test_the_core_metrics_regex_survives_the_new_field(self):
        d = tempfile.mkdtemp()
        jobs = self._jobs()
        self._sweep(d, jobs, [])
        out = self._sweep(d, jobs, [])
        line = [l for l in out.splitlines() if "scanned" in l][0]
        self.assertIsNotNone(re.search(
            r"_(\d+) shown · (\d+) matched · (\d+) scanned · (\d+) boards",
            line))
        self.assertIsNotNone(re.match(r"^_.*scanned", line))



# ---------------------------------------------------------------- floorcheck --

def _series(values, lane="fast", rc=0, key="shortlist", now=None, step_min=5):
    """Synthetic events.jsonl records, oldest first, ending just before `now`.

    A value of None writes a record WITHOUT the metric, which is how the real
    log looks for every run older than the day the counter was added.
    """
    now = now or datetime(2026, 10, 29, 22, 0, tzinfo=timezone.utc)
    out = []
    for i, v in enumerate(values):
        ts = now - timedelta(minutes=step_min * (len(values) - i))
        row = {"ts": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "label": lane, "rc": rc}
        if v is not None:
            row[key] = v
        out.append(row)
    return out


NOW = datetime(2026, 10, 29, 22, 0, tzinfo=timezone.utc)


class TestFloorCheck(unittest.TestCase):
    """The gap between "the lane failed" and "a board went quiet": every lane
    exits 0, every board answers, and the candidate count falls off a cliff.

    Written after the seen-skip landed, when `matched` stopped being a usable
    health signal and nothing was watching what replaced it."""

    def test_a_sustained_collapse_trips(self):
        v = fcheck.assess(_series([236] * 12 + [9, 11, 8]), "fast", now=NOW)
        self.assertFalse(v.ok)
        self.assertTrue(v.judged)
        self.assertEqual(v.values, [9, 11, 8])
        self.assertEqual(v.median, 236)

    def test_one_low_run_is_a_blip(self):
        v = fcheck.assess(_series([236] * 12 + [9, 236, 237]), "fast", now=NOW)
        self.assertTrue(v.ok)

    def test_even_the_newest_run_alone_is_a_blip(self):
        """The tempting rule is "alert when the latest run is low". A single
        timeout against one slow platform does that most weeks."""
        v = fcheck.assess(_series([236] * 12 + [236, 237, 9]), "fast", now=NOW)
        self.assertTrue(v.ok)

    def test_a_missing_metric_is_not_a_zero(self):
        """410 of the 468 records in events.jsonl had no `shortlist` field the
        day this was written, because the counter was added that afternoon.
        Reading those as 0 would drag the median below the floor and then
        report the collapse it had just invented."""
        v = fcheck.assess(_series([None] * 300 + [236] * 12 + [236, 237, 236]),
                          "fast", now=NOW)
        self.assertTrue(v.ok)
        self.assertEqual(v.median, 236)

    def test_failed_runs_are_not_low_readings(self):
        """A failed run's footer is absent or truncated and cronwrap has
        already alerted on it. Counting it here turns one failure into a
        second, differently-worded alert."""
        rows = (_series([236] * 15, now=NOW - timedelta(hours=1))
                + _series([0, 0, 0], rc=1, now=NOW))
        v = fcheck.assess(rows, "fast", now=NOW)
        self.assertTrue(v.ok)
        self.assertEqual(v.values, [236, 236, 236])

    def test_true_is_not_a_count(self):
        """isinstance(True, int) is True in Python."""
        rows = _series([236] * 12 + [236, 237, 236])
        rows[-1]["shortlist"] = True
        v = fcheck.assess(rows, "fast", now=NOW)
        self.assertEqual(v.values, [236, 236, 237])

    def test_other_lanes_do_not_pollute(self):
        rows = (_series([236] * 15)
                + _series([0, 0, 0], lane="verify", now=NOW))
        v = fcheck.assess(rows, "fast", now=NOW)
        self.assertTrue(v.ok)
        self.assertEqual(v.values, [236, 236, 236])

    def test_a_thin_history_is_not_judged(self):
        v = fcheck.assess(_series([236] * 5), "fast", now=NOW)
        self.assertTrue(v.ok)
        self.assertFalse(v.judged)
        self.assertIn("not judging", v.note)

    def test_a_median_too_small_to_divide_is_not_judged(self):
        """`hydrated` sits at 4 since the seen-skip landed, so 40% of it is
        noise. The checker has to refuse rather than alert."""
        v = fcheck.assess(_series([4] * 15, key="hydrated"), "fast",
                          metric="hydrated", now=NOW)
        self.assertTrue(v.ok)
        self.assertFalse(v.judged)
        self.assertIn("too small", v.note)

    def test_the_baseline_ages_out_and_the_check_goes_quiet(self):
        """Documented drift, asserted so it cannot surprise anyone: a collapse
        that outlives the window becomes the new normal. That is why this
        alerts rather than being the thing anyone reads."""
        rows = (_series([236] * 15, now=NOW - timedelta(days=20))
                + _series([9, 8, 7], now=NOW))
        v = fcheck.assess(rows, "fast", now=NOW)
        self.assertTrue(v.ok)
        self.assertFalse(v.judged)

    def test_the_collapse_cannot_lower_its_own_baseline(self):
        rows = _series([100, 100, 100, 1, 1, 1])
        v = fcheck.assess(rows, "fast", recent_n=3, min_baseline=3, now=NOW)
        self.assertEqual(v.median, 100)        # not median(100,100,100,1,1,1)
        self.assertFalse(v.ok)

    def test_a_value_exactly_at_the_floor_is_not_a_collapse(self):
        v = fcheck.assess(_series([100] * 12 + [40, 1, 1]), "fast", now=NOW)
        self.assertTrue(v.ok)                  # 40 == 0.4 * 100, compared >=

    def test_every_watched_lane_is_a_real_lane(self):
        """A typo in LANES would not fail - it would silently never judge."""
        for lane in fcheck.LANES:
            self.assertIn(lane, logq.CADENCE)


class TestOverdueLimit(unittest.TestCase):
    """The rule that decides whether the morning check cries wolf.

    Worth its own tests because the failure mode is not a crash, it is a
    warning the reader learns to ignore - and a cadence check nobody reads is
    the same as no cadence check.
    """

    @staticmethod
    def _at(day, hm):
        h, m = map(int, hm.split(":"))
        return datetime(2026, 12, day, h, m).astimezone()

    def _gaps(self, runs, now, days=1.0):
        """Every lane healthy up to `now` except the ones given in `runs`."""
        rows = [{"label": lane, "_dt": dt}
                for lane, dts in runs.items() for dt in dts]
        for lane in logq.CADENCE:
            if lane not in runs:
                rows.append({"label": lane, "_dt": now})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            found = logq.gaps(rows, days, now=now)
        return found, buf.getvalue()

    def test_every_lane_tolerates_its_own_overnight_gap(self):
        """The last run of one day to the first of the next, per lane, is one
        cadence of scheduled time. This is the old every-morning false alarm."""
        for lane, last, first in (("fast", "19:55", "07:00"),
                                  ("daily", "19:37", "07:07"),
                                  ("verify", "18:25", "08:25")):
            _, hours, window = logq.CADENCE[lane]
            quiet = logq.scheduled_silence(self._at(15, last),
                                           self._at(16, first), window)
            self.assertAlmostEqual(quiet, hours, msg=lane)
            self.assertLess(quiet, logq.overdue_limit(hours, window), lane)

    def test_the_night_itself_is_never_silence(self):
        self.assertEqual(logq.scheduled_silence(
            self._at(15, "20:00"), self._at(16, "07:00"), (7, 19)), 0)

    def test_a_multi_day_outage_counts_each_day_once(self):
        self.assertAlmostEqual(logq.scheduled_silence(
            self._at(14, "12:00"), self._at(16, "12:00"), (7, 19)), 26.0)

    def test_an_all_day_lane_counts_every_hour(self):
        self.assertAlmostEqual(logq.scheduled_silence(
            self._at(14, "18:40"), self._at(16, "18:40"), None), 48.0)

    def test_an_all_day_lane_keeps_the_plain_cadence_rule(self):
        for hours in (24.0, 168.0):
            self.assertEqual(logq.overdue_limit(hours, None), hours * 2.5)

    def test_the_midday_outage_is_overdue_while_it_is_open(self):
        """2026-12-16, replayed: last run 11:55, checked at 15:40."""
        found, out = self._gaps({"fast": [self._at(16, "11:55")]},
                                self._at(16, "15:40"))
        self.assertTrue(found)
        self.assertRegex(out, r"fast +last ran 3\.8h ago")

    def test_a_good_run_does_not_erase_the_outage(self):
        found, out = self._gaps({"fast": [self._at(16, "11:55"),
                                          self._at(16, "15:40")]},
                                self._at(16, "15:41"))
        self.assertTrue(found)
        self.assertIn("none - every lane", out)     # nothing is overdue NOW
        self.assertRegex(out, r"fast +2026-12-16 11:55 -> 2026-12-16 15:40"
                              r" +3\.8h")

    def test_an_outage_that_began_before_the_window_is_still_whole(self):
        found, out = self._gaps({"fast": [self._at(14, "12:00"),
                                          self._at(16, "12:00")]},
                                self._at(16, "12:01"))
        self.assertTrue(found)
        self.assertIn("26.0h", out)

    def test_a_gap_that_closed_before_the_window_is_not_repeated(self):
        found, out = self._gaps({"fast": [self._at(14, "09:00"),
                                          self._at(14, "15:00"),
                                          self._at(16, "15:00")]},
                                self._at(16, "15:01"), days=0.5)
        self.assertNotIn("2026-12-14 09:00", out)

    def test_a_normal_night_and_one_missed_tick_are_quiet(self):
        found, out = self._gaps({"fast": [self._at(15, "19:55"),
                                          self._at(16, "07:00"),
                                          self._at(16, "07:10")]},
                                self._at(16, "07:12"))
        self.assertFalse(found, out)

    def test_before_dawn_no_windowed_lane_is_overdue(self):
        found, out = self._gaps({"fast": [self._at(15, "19:55")],
                                 "daily": [self._at(15, "19:37")],
                                 "verify": [self._at(15, "18:25")]},
                                self._at(16, "06:30"), days=0.2)
        self.assertFalse(found, out)

    def test_the_weekday_lane_is_not_overdue_on_sunday_night(self):
        """health last runs Friday 06:50. 2026-12-20 is a Sunday."""
        runs = {"health": [self._at(18, "06:50")]}
        found, out = self._gaps(runs, self._at(20, "22:00"), days=3)
        self.assertFalse(found, out)
        found, out = self._gaps(runs, self._at(22, "22:00"), days=3)
        self.assertTrue(found, out)

    def test_a_lane_with_no_runs_at_all_is_reported(self):
        found, out = self._gaps({"daily": []}, self._at(16, "12:00"))
        self.assertTrue(found)
        self.assertRegex(out, r"daily +NO RUNS")

    def test_gaps_sets_the_exit_code_the_verdict_is_built_from(self):
        keep_events, keep_argv = logq.EVENTS, sys.argv
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "events.jsonl")
            now = datetime.now(timezone.utc)
            def run(lanes):
                with open(path, "w") as fh:
                    for lane in lanes:
                        fh.write(json.dumps({"ts": now.isoformat(),
                                             "label": lane}) + "\n")
                with contextlib.redirect_stdout(io.StringIO()):
                    return logq.main()
            try:
                logq.EVENTS, sys.argv = path, ["logq.py", "--gaps"]
                self.assertEqual(run(logq.CADENCE), 0)
                self.assertEqual(run([x for x in logq.CADENCE
                                      if x != "daily"]), 1)
            finally:
                logq.EVENTS, sys.argv = keep_events, keep_argv

    def test_the_description_and_the_window_agree(self):
        """The window is a second copy of what the desc string already says,
        and a copy that can drift silently is worse than no copy."""
        for lane, (desc, hours, window) in logq.CADENCE.items():
            m = re.search(r"(\d\d)-(\d\d)$", desc)
            if window is None:
                self.assertIsNone(m, f"{lane} desc names a window, field is None")
            else:
                self.assertIsNotNone(m, f"{lane} has a window, desc does not")
                self.assertEqual((int(m.group(1)), int(m.group(2))), window, lane)


class TestHeartbeat(unittest.TestCase):
    """The only alert that can report this machine being off."""

    def _beat(self, reason=None, now=1_800_000_000):
        sent = []
        keep = ns.deliver, ns.HEARTBEAT_FILE, ns.PENDING
        with tempfile.TemporaryDirectory() as d:
            try:
                ns.HEARTBEAT_FILE = os.path.join(d, "hb")
                ns.PENDING = os.path.join(d, "pending")
                ns.deliver = lambda p, tp, **k: sent.append((p, tp)) or reason
                got = ns.heartbeat("some-topic", now=now)
                return (got, sent, os.path.exists(ns.HEARTBEAT_FILE),
                        os.path.exists(ns.PENDING))
            finally:
                ns.deliver, ns.HEARTBEAT_FILE, ns.PENDING = keep

    def test_every_beat_replaces_the_last_instead_of_adding_one(self):
        """The sequence id is what makes it a switch. Without a fixed one,
        every beat would schedule its own alert and all would be delivered."""
        ids = {self._beat(now=n)[1][0][0]["sequence_id"]
               for n in (1_800_000_000, 1_800_000_900)}
        self.assertEqual(len(ids), 1)

    def test_the_alert_is_scheduled_and_never_immediate(self):
        _, sent, _, _ = self._beat()
        self.assertEqual(sent[0][0]["delay"], f"{ns.HEARTBEAT_MIN}m")

    def test_a_failed_beat_is_neither_recorded_nor_queued(self):
        """Recorded, the selftest would call a dead switch armed. Queued, a
        late delivery would vouch for a machine that may be off."""
        got, _, recorded, queued = self._beat(reason="URLError: down")
        self.assertEqual(got, "URLError: down")
        self.assertFalse(recorded)
        self.assertFalse(queued)

    def test_an_accepted_beat_is_recorded(self):
        got, _, recorded, _ = self._beat()
        self.assertIsNone(got)
        self.assertTrue(recorded)

    def test_a_missing_or_torn_record_is_not_an_age(self):
        keep = ns.HEARTBEAT_FILE
        with tempfile.TemporaryDirectory() as d:
            try:
                ns.HEARTBEAT_FILE = os.path.join(d, "hb")
                self.assertIsNone(ns.heartbeat_age())
                with open(ns.HEARTBEAT_FILE, "w"):
                    pass
                self.assertIsNone(ns.heartbeat_age())
            finally:
                ns.HEARTBEAT_FILE = keep

    def test_the_alert_outlasts_two_missed_beats(self):
        """The watchdog timer is every 15 minutes."""
        self.assertGreaterEqual(ns.HEARTBEAT_MIN, 45)

    def test_the_watchdog_beats_before_any_check_can_exit(self):
        with open(os.path.join(HERE, "watchdog.sh")) as fh:
            sh = fh.read()
        self.assertIn("./notify_send.py --heartbeat || true", sh)
        self.assertLess(sh.index("--heartbeat || true"),
                        sh.index("# --- 1. cron itself"))


class TestFloorCheckExitCodes(unittest.TestCase):
    """watchdog.sh branches on the exit code, and it must be able to tell "the
    sweep collapsed" (1) from "this checker is broken" (2). Folding those
    together would let a bug in floorcheck.py impersonate the outage it exists
    to find."""

    def _run(self, rows, argv):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "events.jsonl")
        with open(path, "w") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
        keep_events, keep_argv = logq.EVENTS, sys.argv
        buf = io.StringIO()
        try:
            logq.EVENTS = path
            sys.argv = ["floorcheck.py"] + argv
            with contextlib.redirect_stdout(buf):
                rc = fcheck.main()
        finally:
            logq.EVENTS, sys.argv = keep_events, keep_argv
        return rc, buf.getvalue()

    def test_healthy_is_rc_0_and_quiet_says_nothing(self):
        rc, out = self._run(_series([236] * 15, now=datetime.now(timezone.utc)),
                            ["--quiet", "--lane", "fast"])
        self.assertEqual(rc, 0)
        self.assertEqual(out, "")

    def test_a_collapse_is_rc_1_and_names_the_lane(self):
        rows = _series([236] * 12 + [9, 8, 7], now=datetime.now(timezone.utc))
        rc, out = self._run(rows, ["--quiet", "--lane", "fast"])
        self.assertEqual(rc, 1)
        self.assertIn("fast", out)
        self.assertIn("collapsed", out)

    def test_a_bad_invocation_is_rc_2_not_rc_1(self):
        r = subprocess.run([sys.executable, os.path.join(HERE, "floorcheck.py"),
                            "--metric", "no-such-metric"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)

    def test_watchdog_branches_on_all_three_codes(self):
        with open(os.path.join(HERE, "watchdog.sh")) as fh:
            wd = fh.read()
        self.assertIn("./floorcheck.py --quiet", wd)
        arm = wd.split("floorcheck.py --quiet")[1][:600]
        for code in ("0)", "1)", "*)"):
            self.assertIn(code, arm)
        self.assertIn("note", arm)



class TestAProvinceNamedToExcludeItIsNotALocation(unittest.TestCase):
    """"Canada Wide - Excluding Quebec" is not a Quebec posting.

    Safe Software files four Canada-wide DevOps reqs under that string.
    provinces_of read it as {"QC"} - the single province they cannot be done
    from - which cost in both directions and said nothing either way:
    `--province ON` dropped all four, because a non-empty set that does not
    intersect is a miss, while `--province QC` offered them up. The job the
    radar was shown to have missed was on this board.
    """

    def test_a_country_wide_posting_that_rules_one_province_out_is_not_pinned(self):
        self.assertEqual(jr.provinces_of("Canada Wide - Excluding Quebec"),
                         set())

    def test_a_province_named_positively_survives_an_exclusion_elsewhere(self):
        """The slash is a location separator, so the clause ends at it. Safe
        Software's own HR reqs read exactly like this."""
        self.assertEqual(
            jr.provinces_of("British Columbia / Canada Wide - Excluding Quebec"),
            {"BC"})

    def test_a_comma_continues_an_exclusion_list_rather_than_ending_it(self):
        """"excluding Quebec, Alberta" excludes both. Ending the clause at
        the comma would have collected Alberta as a location."""
        self.assertEqual(jr.provinces_of("Canada excluding Quebec, Alberta"),
                         set())

    def test_the_other_ways_a_board_says_it(self):
        for loc in ("Canada (except Quebec)",
                    "Anywhere in Canada outside of Quebec",
                    "Canada, excl. Quebec",
                    "All provinces other than Quebec"):
            self.assertEqual(jr.provinces_of(loc), set(), loc)

    def test_the_fifty_three_alberta_postings_case_still_holds(self):
        """The regression guard already in job_radar: folding US state codes
        to lowercase made "or" match in "Remote (ON, AB, BC, or NS Only)" and
        silently dropped 53 Canadian postings. The word "or" is not an
        exclusion marker and must not become one.

        NS is absent, and that is PRE-EXISTING, not the exclusion change:
        PROV_CODE requires a comma, slash or bracket before a bare code, and
        here NS is preceded by "or ". Verified against HEAD before writing
        this - the original two lines return the same three. Recorded rather
        than fixed: a job eligible in ON/AB/BC/NS still matches those three,
        so only `--province NS` loses it. Widening PROV_CODE's prefix is a
        separate change with its own regression surface - the prefix is what
        stops "or" and other English words matching.
        """
        self.assertEqual(jr.provinces_of("Remote (ON, AB, BC, or NS Only)"),
                         {"ON", "AB", "BC"})

    def test_plain_locations_are_untouched(self):
        self.assertEqual(jr.provinces_of("Toronto, Ontario"), {"ON"})
        self.assertEqual(jr.provinces_of("Montreal, QC"), {"QC"})
        self.assertEqual(jr.provinces_of("Canada Wide"), set())

    def test_an_empty_province_set_is_kept_by_every_province_filter(self):
        """Which is what makes the empty answer the RIGHT one rather than a
        second way to lose the job. If this filter ever stops keeping the
        empty set, the fix above becomes the bug it replaced."""
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            body = fh.read()
        self.assertIn('if not j["provinces"] or (set(j["provinces"]) & provs)',
                      body)


class TestABoardSlugShorterThanItsCompanyName(unittest.TestCase):
    """How ashby/safe stayed invisible for the radar's whole existence.

    variants() strips legal suffixes (Inc, Ltd) and tier 2 APPENDS
    descriptive ones - software, labs, technologies. It never removes them,
    so "Safe Software" produced safesoftware and safe-software and never
    `safe`, which is the real board and carries four Canada-wide DevOps reqs.

    The file's own comment explains why nobody had done this: stripping
    descriptors probes generic words, and generic words are how five
    Recruitee DEMO accounts got into targets.json. So the tokens are kept
    apart from variants(), probed last, and never added on the strength of a
    200 - `lever/safe` answers with 25 postings and belongs to a DIFFERENT
    company ("Security Researcher II (WAF)", "SDE III - Engineering
    Productivity"), which is the whole reason for the identity test.
    """

    @classmethod
    def setUpClass(cls):
        cls.dc = _mod("dc_short", "discover.py")

    def test_the_board_we_missed_is_now_a_candidate(self):
        self.assertIn("safe", self.dc.shortened("Safe Software"))

    def test_it_strips_the_descriptors_a_company_drops_from_its_own_slug(self):
        self.assertIn("juniper", self.dc.shortened("Juniper Networks"))
        self.assertIn("coconut", self.dc.shortened("Coconut Software"))

    def test_nothing_to_strip_costs_nothing(self):
        """The common case. A single-word name and a name carrying only a
        legal suffix both produce no extra probe at all."""
        self.assertEqual(self.dc.shortened("Shopify"), [])
        self.assertEqual(self.dc.shortened("Trolley"), [])
        self.assertEqual(self.dc.shortened("Tecsys Inc."), [])

    def test_it_is_one_or_two_tokens_not_nine(self):
        """Why this is affordable on the nightly mail run while tier 2 is
        not: tier 2 adds nine embellishments, this adds the concatenated and
        dashed form of one shorter name."""
        for name in ("Safe Software", "Juniper Networks", "Coconut Software"):
            self.assertLessEqual(len(self.dc.shortened(name)), 2, name)

    def test_the_demo_account_case_is_produced_and_therefore_guarded(self):
        """"Enterprise Solutions Inc" -> `enterprise`, which is a live
        Recruitee demo board answering 200 with sample postings. The
        generator does produce it; what must never happen is adding it."""
        self.assertIn("enterprise",
                      self.dc.shortened("Enterprise Solutions Inc"))

    def test_the_honest_tokens_are_unchanged(self):
        """variants() keeps its measured tiering: all twelve boards the mail
        channel has found answered on tier 1, and this change must not add a
        single request to that path."""
        self.assertEqual(self.dc.variants("Safe Software", 1),
                         ["safe-software", "safesoftware"])
        self.assertNotIn("safe", self.dc.variants("Safe Software", 2))

    def test_resolve_employer_probes_it_last_and_only_after_a_miss(self):
        with open(os.path.join(HERE, "discover.py")) as fh:
            body = fh.read()
        self.assertIn("for tier in (1, 2, 3):", body)
        self.assertIn("if tier > 1 and hits:", body)
        self.assertIn("shortened(name) if tier == 3 else variants(name, tier)",
                      body)

    def test_the_identity_test_picks_the_board_not_the_posting_count(self):
        """`safe` answers on Ashby with 25 postings and on Lever with 16, and
        the Lever board is a different company. Taking the biggest board and
        stopping there returns "unverified" and throws the right one away
        unexamined - and with tier 3 probing deliberately generic tokens,
        that collision is the expected case rather than a curiosity. So the
        hits are walked in size order until a mailed title confirms one."""
        with open(os.path.join(HERE, "discover.py")) as fh:
            body = fh.read()
        self.assertIn("for _n, p, t in hits[:3]:", body)
        self.assertIn("if mt:", body)
        self.assertIn("break", body)

    def test_a_board_we_already_poll_reads_as_already_not_as_a_lookalike(self):
        """The wart this change left behind until it was measured. ashby/safe
        went into targets.json, so the probe correctly skipped it as one we
        have - and then reported "Safe Software" as a live board whose mailed
        title is missing, against lever/safe, a different company. A board we
        poll has to match on the SHORT token too, or the nightly report
        recommends checking a lookalike for a job already covered."""
        with open(os.path.join(HERE, "inbox.py")) as fh:
            body = fh.read()
        self.assertIn("dc.variants(name, 1) + dc.shortened(name)", body)

    def test_a_shortened_hit_is_never_written_into_targets(self):
        """The guard the _recruitee_note asks for, as a test rather than a
        warning. --add writes `found`; a shortened hit lands in `maybe` and
        is printed for a human to decide."""
        with open(os.path.join(HERE, "discover.py")) as fh:
            body = fh.read()
        add = body.split("if a.add and found and tg is not None:")[1][:400]
        self.assertIn("for s, t in found:", add)
        self.assertNotIn("maybe", add)


class TestTheAlertSaysSomethingStillTrue(unittest.TestCase):
    """What the alert tells you to do has to still be worth doing.

    The 2026-11-28 07:17 push - the one that reached the phone when the
    acceptance envelope lapsed - ended with "Cut the footprint with _cadence
    in targets.json". The cadence had gone in on 11-21. For nine days the
    alert handed out advice from before the fix it was reporting on, which is
    how a remedy line stops being read: the reader checks, finds it already
    done, and skips the sentence next time.

    The same push opened with "25 429s in one daily run". It was 25 refused
    board READS - one log line each - and behind a Workday line sit up to 14
    real requests. Both counters have always counted lines (see
    TestCeilingsClearTheirOwnWorstCase); the alert was the last place still
    calling them requests.
    """

    rc_mod = None

    @classmethod
    def setUpClass(cls):
        cls.rc_mod = _mod("rc_msg", "ratecheck.py")

    def _alert(self, tg, challenged=True, n=25):
        """-> the printed alert for one dark run, against `tg` as config."""
        rc_mod = self.rc_mod
        d = tempfile.mkdtemp()
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
        tail = (": Too Many Requests (cf-mitigated: challenge)" if challenged
                else ": Too Many Requests")
        lines = ["# Job Radar - NEW SINCE LAST RUN - " + ts]
        lines += [f"- workday/Waterloo: HTTPError HTTP Error 429{tail}"] * n
        with open(os.path.join(d, "radar.log"), "w") as fh:
            fh.write("\n".join(lines) + "\n")
        tgf = os.path.join(d, "targets.json")
        with open(tgf, "w") as fh:
            json.dump(tg, fh)
        keep = (rc_mod.HERE, rc_mod.LANES, jr.TARGETS, sys.argv)
        buf = io.StringIO()
        try:
            rc_mod.HERE = d
            rc_mod.LANES = (("daily", "radar.log"),)
            jr.TARGETS = tgf
            sys.argv = ["ratecheck.py", "--days", "2"]
            with contextlib.redirect_stdout(buf):
                rc_mod.main()
        finally:
            rc_mod.HERE, rc_mod.LANES, jr.TARGETS, sys.argv = keep
        out = buf.getvalue()
        hit = [l for l in out.splitlines() if "!!" in l]
        self.assertTrue(hit, f"no alert in:\n{out}")
        return hit[0]

    def test_the_alert_does_not_call_refused_reads_requests(self):
        msg = self._alert({})
        self.assertIn("25 board reads refused in one daily run", msg)
        self.assertNotIn("25 429s", msg)

    def test_an_unpaced_platform_is_still_told_to_cut_its_footprint(self):
        """The old advice was not wrong, it was DONE. On a platform polled
        every run it is still the first move, so it has to survive."""
        msg = self._alert({})
        self.assertIn("Cut the footprint with _cadence", msg)

    def test_a_paced_platform_is_not_told_to_do_what_it_already_did(self):
        msg = self._alert({"_cadence": {"workday": {"hours": [7, 11, 15, 19]}}})
        self.assertNotIn("Cut the footprint", msg)
        self.assertIn("already paced to 4 hours a day", msg)
        self.assertIn("CHANGE in size", msg)

    def test_a_real_throttle_still_points_at_the_burst_cap(self):
        """The challenge/throttle split is the whole reason this file reads
        cf-mitigated. Fixing the challenge branch must not blunt the other."""
        msg = self._alert({"_cadence": {"workday": {"hours": [7]}}},
                          challenged=False)
        self.assertIn("rate-limited", msg)
        self.assertIn("WD_TENANT_BURST", msg)
        self.assertNotIn("already paced", msg)

    def test_the_remedy_stays_out_of_the_push_title(self):
        """ntfy truncates a title at 80 characters and the remedy can run to
        three lines. It belongs in the log line, where there is room, not in
        the one string the phone actually shows."""
        with open(os.path.join(HERE, "ratecheck.py")) as fh:
            body = fh.read()
        head = body.split('"title": (')[1].split("),")[0]
        self.assertIn("what", head)
        self.assertNotIn("remedy", head)


class TestRatecheckExitCodes(unittest.TestCase):
    """The checker that watched 116,471 rate-limit errors go by.

    Between 2026-11-15 and 2026-11-18 every Workday board refused most of our
    requests. ratecheck detected it correctly and printed it correctly, then
    `return 0` threw the verdict away, so cronwrap logged the lane as success,
    selftest's tier-4 check asserted only that the parser produced output, and
    morning_check printed VERDICT: clean for three days.

    These tests pin the contract that was missing: 0 clean, 1 throttled, 2
    cannot assess - and that each of the three consumers reads it.
    """

    rc_mod = None

    @classmethod
    def setUpClass(cls):
        cls.rc_mod = _mod("rcheck", "ratecheck.py")

    def _run(self, per_run, argv=("--days", "2", "--quiet")):
        """per_run: 429 counts, one entry per synthetic sweep."""
        rc_mod = self.rc_mod
        d = tempfile.mkdtemp()
        now = datetime.now(timezone.utc)
        lines = []
        for i, n in enumerate(per_run):
            ts = (now - timedelta(minutes=30 * (len(per_run) - i))
                  ).strftime("%Y-%m-%dT%H:%MZ")
            lines.append("# Job Radar - NEW SINCE LAST RUN - " + ts)
            lines += ["- workday/TC Energy: HTTPError HTTP Error 429: "
                      "Too Many Requests"] * n
        with open(os.path.join(d, "radar.log"), "w") as fh:
            fh.write("\n".join(lines) + ("\n" if lines else ""))
        # An EMPTY targets.json on purpose. These cases are about the
        # alert thresholds, and the live config accepts Workday's refusals
        # outright - pointing at it made nine of these tests pass a
        # suppression off as a threshold result. See
        # TestAcceptanceCannotGoDeaf for the envelope's own tests.
        tgf = os.path.join(d, "targets.json")
        with open(tgf, "w") as fh:
            fh.write("{}")
        keep = (rc_mod.HERE, rc_mod.LANES, jr.TARGETS, sys.argv)
        buf = io.StringIO()
        try:
            rc_mod.HERE = d
            rc_mod.LANES = (("daily", "radar.log"),)
            jr.TARGETS = tgf
            sys.argv = ["ratecheck.py"] + list(argv)
            with contextlib.redirect_stdout(buf):
                code = rc_mod.main()
        finally:
            rc_mod.HERE, rc_mod.LANES, jr.TARGETS, sys.argv = keep
        return code, buf.getvalue()

    def test_a_quiet_lane_is_rc_0(self):
        code, out = self._run([0, 0, 0])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "")          # --quiet means quiet

    def test_the_regression_a_throttled_lane_cannot_return_0(self):
        """The exact shape of the incident: one sweep with hundreds of 429s.
        This returned 0 before 2026-11-18, which is why nothing reported it."""
        code, out = self._run([0, 0, 350])
        self.assertNotEqual(code, 0, "a throttled lane reported success")
        self.assertEqual(code, 1)
        self.assertIn("rate-limited", out)

    def test_one_bad_sweep_trips_the_per_run_threshold(self):
        code, _ = self._run([0, self.rc_mod.PER_SWEEP_ALERT])
        self.assertEqual(code, 1)

    def test_a_slow_bleed_trips_the_per_day_threshold(self):
        """Every run under the per-run threshold, the day far over its own.
        This is the fast lane's shape of trouble and the per-run count alone
        is blind to it."""
        per = self.rc_mod.PER_SWEEP_ALERT - 2
        runs = [per] * (self.rc_mod.PER_DAY_ALERT // per + 2)
        self.assertLess(per, self.rc_mod.PER_SWEEP_ALERT)
        self.assertGreater(sum(runs), self.rc_mod.PER_DAY_ALERT)
        code, _ = self._run(runs)
        self.assertEqual(code, 1)

    def test_no_sweeps_is_rc_2_not_rc_0(self):
        """"Nothing logged" must not read as "nothing wrong" - that is the
        same conflation of absence and evidence the verify lane avoids."""
        code, out = self._run([])
        self.assertEqual(code, 2)
        self.assertIn("no sweeps", out)

    def test_the_thresholds_are_still_protective(self):
        """A floor on the tuning. Raising these silently is how this check
        stops firing without anyone editing its logic."""
        self.assertLessEqual(self.rc_mod.PER_SWEEP_ALERT, 5)
        self.assertLessEqual(self.rc_mod.PER_DAY_ALERT, 20)

    def test_the_watchdog_branches_on_all_three_codes(self):
        """15-minute detection. ratecheck's own cron lane is WEEKLY, so after
        its single Monday alert the next look was six days away."""
        with open(os.path.join(HERE, "watchdog.sh")) as fh:
            wd = fh.read()
        self.assertIn("./ratecheck.py --days 2 --quiet", wd)
        arm = wd.split("ratecheck.py --days 2 --quiet")[1].split("esac")[0]
        for code in ("0)", "1)", "*)"):
            self.assertIn(code, arm)
        self.assertIn("note", arm)

    def test_the_morning_check_fails_the_verdict_on_it(self):
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            mc = fh.read()
        self.assertRegex(mc, r"\./ratecheck\.py --days 2 \|\| bad=1")

    def test_a_throttled_board_does_not_block_commits(self):
        """The condition check must stay OUT of the commit-gating tiers.

        The pre-commit hook runs `selftest.py --quick`, which is tiers 1-3, and
        refuses the commit on failure. Being throttled by a third party is a
        fact about the world, not a defect in the diff - gating commits on it
        means a live incident blocks the very commit that fixes the
        monitoring. The system-health watchers read ratecheck directly
        instead, which the two tests above pin.
        """
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        self.assertIn('@check(4, "no lane is being rate-limited")', st)
        for tier in (1, 2, 3):
            self.assertNotIn('@check(%d, "no lane is being rate-limited")'
                             % tier, st)

    def test_the_full_selftest_still_fails_on_it(self):
        """Tier 4 must still be a REAL assertion, not the old parser-only
        check that printed the emergency inside a PASS line."""
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        # To the next decorator, not a fixed slice: the docstring explaining
        # the tier choice is longer than any window worth guessing.
        body = st.split('@check(4, "no lane is being rate-limited")')[1]
        body = body.split("@check(")[0]
        self.assertIn("rc == 1", body)
        self.assertIn("return False", body)




# ------------------------------------------------------- board-add journal --

class TestBoardJournal(unittest.TestCase):
    """The 19:52 inbox lane appends boards to targets.json with no human in the
    loop. Until the journal existed, the only place that showed up was a
    modified file in `git status` - greenhouse/contactmonkey was added on
    2026-10-29, swept the same evening, and still looked like an unexplained
    change on main the next morning."""

    @classmethod
    def setUpClass(cls):
        cls.dc = _mod("dc", "discover.py")

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.tg = os.path.join(self.d, "targets.json")
        with open(self.tg, "w") as fh:
            json.dump({"greenhouse": ["acme"], "workday": []}, fh)
        self.dc.JOURNAL = os.path.join(self.d, "boards_added.log")

    def _lines(self):
        if not os.path.exists(self.dc.JOURNAL):
            return []
        with open(self.dc.JOURNAL) as fh:
            return [l.rstrip() for l in fh if l.strip()]

    def test_every_added_board_is_recorded(self):
        self.dc.add_boards(self.tg, [("greenhouse", "newco")])
        lines = self._lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("greenhouse/newco", lines[0])

    def test_a_tenant_board_records_tenant_and_site(self):
        """Workday targets are dicts, and str() of one is unreadable."""
        self.dc.add_boards(self.tg, [("workday", {"tenant": "t1",
                                                  "site": "s1"})])
        self.assertIn("workday/t1:s1", self._lines()[0])

    def test_a_duplicate_records_nothing(self):
        self.dc.add_boards(self.tg, [("greenhouse", "newco")])
        self.dc.add_boards(self.tg, [("greenhouse", "newco")])
        self.assertEqual(len(self._lines()), 1)

    def test_an_already_present_board_records_nothing(self):
        self.assertEqual(self.dc.add_boards(self.tg, [("greenhouse", "acme")]),
                         [])
        self.assertEqual(self._lines(), [])

    def test_it_appends_rather_than_replaces(self):
        self.dc.add_boards(self.tg, [("greenhouse", "one")])
        self.dc.add_boards(self.tg, [("greenhouse", "two")])
        self.assertEqual(len(self._lines()), 2)

    def test_an_unwritable_journal_does_not_cost_the_board(self):
        """targets.json has already been replaced by the time the journal is
        written. Letting an OSError here propagate would turn a cosmetic
        problem into a lost board."""
        self.dc.JOURNAL = os.path.join(self.d, "no-such-dir", "x.log")
        added = self.dc.add_boards(self.tg, [("greenhouse", "newco")])
        self.assertEqual(added, [("greenhouse", "newco")])
        with open(self.tg) as fh:
            self.assertIn("newco", json.load(fh)["greenhouse"])

    def test_the_line_parses_the_way_morning_check_parses_it(self):
        """morning_check.sh splits on the first space and calls
        fromisoformat on the head. The two have to agree."""
        self.dc.add_boards(self.tg, [("greenhouse", "newco")])
        head, _, rest = self._lines()[0].partition(" ")
        dt = datetime.fromisoformat(head.replace("Z", "+00:00"))
        self.assertIsNotNone(dt.tzinfo)
        self.assertIn("added by", rest)

    def test_morning_check_actually_reads_the_journal(self):
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            mc = fh.read()
        self.assertIn("boards_added.log", mc)
        self.assertIn("targets.json has uncommitted board additions", mc)

    # -- rotation ----------------------------------------------------------
    # boards_added.log matches the *.log stanza in logrotate.conf: weekly,
    # copytruncate, dateext. The first reader opened the live file only, so
    # on 2026-12-06 - a Sunday, 03:17 rotation - section 8 printed "none
    # recorded yet" while lever/numeris and greenhouse/opentable, added the
    # day before, sat in boards_added.log-2026-12-06 one directory listing
    # away. The uncommitted-targets warning fired underneath it with nothing
    # to explain it.

    def _write(self, suffix, lines, gz=False):
        path = self.dc.JOURNAL + suffix
        opener = gzip.open if gz else open
        with opener(path, "wt") as fh:
            for l in lines:
                fh.write(l + "\n")
        return path

    @staticmethod
    def _stamp(days_ago):
        return (datetime.now(timezone.utc)
                - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_the_sunday_rotation_no_longer_hides_the_week(self):
        """The exact 2026-12-06 shape: live file truncated to nothing, the
        week's additions in the dated generation beside it."""
        self._write("", [])                             # truncated, 0 bytes
        self._write("-2026-12-06", [
            f"{self._stamp(1)} lever/numeris added by inbox.py",
            f"{self._stamp(1)} greenhouse/opentable added by inbox.py"])
        rows = self.dc.journal_rows(7)
        self.assertEqual(len(rows), 2)
        self.assertIn("lever/numeris", rows[0])
        self.assertIn("greenhouse/opentable", rows[1])

    def test_a_compressed_generation_is_read_too(self):
        """delaycompress means only the newest generation is plaintext; every
        older one is .gz, and 12 of them are kept."""
        self._write("-2026-11-29.gz",
                    [f"{self._stamp(3)} lever/baselane added by inbox.py"],
                    gz=True)
        self.assertEqual(len(self.dc.journal_rows(7)), 1)

    def test_a_line_in_two_generations_is_reported_once(self):
        """copytruncate leaves a window in which a write can land in both the
        copy and the truncated original. A board listed twice reads as the
        lane having added it twice."""
        line = f"{self._stamp(1)} ashby/redis added by inbox.py"
        self._write("", [line])
        self._write("-2026-12-06", [line])
        self.assertEqual(self.dc.journal_rows(7), [line])

    def test_rows_come_back_oldest_first_across_generations(self):
        """glob order is by filename, so a generation can hold rows older
        than ones already collected from the live file."""
        self._write("", [f"{self._stamp(1)} greenhouse/new added by inbox.py"])
        self._write("-2026-11-29.gz",
                    [f"{self._stamp(5)} greenhouse/old added by inbox.py"],
                    gz=True)
        rows = self.dc.journal_rows(30)
        self.assertEqual([r.split()[1] for r in rows],
                         ["greenhouse/old", "greenhouse/new"])

    def test_the_window_still_bounds_what_is_reported(self):
        """Reading 12 generations must not turn --days into a no-op."""
        self._write("-2026-11-29.gz",
                    [f"{self._stamp(40)} greenhouse/ancient added by inbox.py",
                     f"{self._stamp(2)} greenhouse/recent added by inbox.py"],
                    gz=True)
        rows = self.dc.journal_rows(7)
        self.assertEqual(len(rows), 1)
        self.assertIn("greenhouse/recent", rows[0])

    def test_an_unreadable_generation_does_not_lose_the_others(self):
        self._write("", [f"{self._stamp(1)} lever/good added by inbox.py"])
        bad = self._write("-2026-12-06", ["x"])
        os.chmod(bad, 0o000)
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                rows = self.dc.journal_rows(7)
        finally:
            os.chmod(bad, 0o644)
        self.assertEqual(len(rows), 1)
        self.assertIn("cannot read", err.getvalue())

    def test_nothing_at_all_still_reads_as_nothing(self):
        self.assertEqual(self.dc.journal_rows(7), [])

    def test_a_window_of_none_means_every_generation_entire(self):
        """What lets section 8 tell "nothing has ever been recorded" from
        "nothing in your window"."""
        self._write("", [f"{self._stamp(400)} greenhouse/ancient added by x"])
        self.assertEqual(self.dc.journal_rows(7), [])
        self.assertEqual(len(self.dc.journal_rows(None)), 1)

    def test_morning_check_separates_quiet_today_from_never(self):
        """The default window is 1 day and the inbox lane adds a board every
        few days, so "quiet today" is the common case. Reporting it as "none
        recorded yet" is the same false reassurance the rotation bug gave:
        on 2026-12-14 it printed exactly that while ashby/ashby and
        lever/xsolla sat in the journal, added 2 and 4 days earlier."""
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            mc = fh.read()
        sec = mc.split("8. boards the mail lane added itself")[1]
        sec = sec.split("---- 9.")[0]
        self.assertIn("journal_rows(None)", sec)
        self.assertIn("none in the last", sec)
        self.assertIn("none recorded yet", sec)
        # "never" must be reachable only when the unwindowed read is empty.
        tail = sec.split("journal_rows(None)")[1]
        self.assertLess(tail.index("none in the last"),
                        tail.index("none recorded yet"))

    def test_morning_check_uses_the_shared_walk(self):
        """Section 8 must not grow a second copy of the generation walk - a
        duplicate of it is what went stale at the first rotation."""
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            mc = fh.read()
        sec = mc.split("8. boards the mail lane added itself")[1]
        sec = sec.split("---- 9.")[0]
        self.assertIn("discover.journal_rows", sec)
        self.assertNotIn("open(", sec)

    def test_the_journal_lives_next_to_the_config_it_describes(self):
        fresh = _mod("dc2", "discover.py")
        self.assertEqual(os.path.dirname(fresh.JOURNAL),
                         os.path.dirname(fresh.TARGETS))


class TestMorningCheckArgs(unittest.TestCase):
    """The window is a positional day count. `--days 7` used to be accepted
    silently and then misread three different ways - logq.py refused it,
    the heading read "last --daysd", and section 8 raised ValueError on
    float("--days"). The run ended on "something above needs a look" with
    nothing above actually wrong."""

    def _run(self, *args):
        return subprocess.run(["./morning_check.sh", *args], cwd=HERE,
                              capture_output=True, text=True, timeout=60)

    def test_a_flag_shaped_window_is_refused_before_any_work(self):
        r = self._run("--days", "7")
        self.assertEqual(r.returncode, 2)
        self.assertIn("positional", r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertNotIn("lane activity", r.stdout)

    def test_a_non_numeric_window_is_refused(self):
        self.assertEqual(self._run("yesterday").returncode, 2)

    def _guard(self, value):
        """The guard alone, not the whole check - a valid window would run
        every lane query and the tier-4 smoke sweep."""
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            body = fh.read()
        block = "case \"$DAYS\"" + body.split("case \"$DAYS\"")[1]
        block = block.split("esac")[0] + "esac"
        return subprocess.run(["bash", "-c", f'DAYS={value!r}\n{block}'],
                              capture_output=True, text=True,
                              timeout=20).returncode

    def test_a_fractional_window_is_still_allowed(self):
        """ratecheck and the lane table are both asked about 0.5d windows."""
        self.assertEqual(self._guard("0.5"), 0)
        self.assertEqual(self._guard("10"), 0)

    def test_the_guard_refuses_what_float_would_refuse(self):
        for bad in ("--days", "yesterday", "", "1.2.3", "7d"):
            with self.subTest(arg=bad):
                self.assertEqual(self._guard(bad), 2)




# -------------------------------------------------------------- title veto --

class TestTitleVeto(unittest.TestCase):
    """The one rule that can LOWER a tier, so the one that can hide a job.

    Added 2026-10-29 after "Water/Wastewater Infrastructure Specialist" at the
    Government of Alberta alerted at score 16: tier 4 from
    '(cloud|infrastructure|infra) (engineer|...|specialist)', +2 mid, +2 for
    "escalation" in the JD, clearing the notify threshold of 15 by one point.
    The rule was not wrong - "infrastructure" is core DevOps vocabulary and
    core civil-engineering vocabulary at the same time."""

    def group(self, name):
        """-> (subject, rescue) for one named veto group.

        Reaching for a group by name rather than by index: the order in
        titles.json carries no meaning, and a test that depended on it would
        break the first time a group was inserted above another."""
        for gname, subject, rescue in jr.TITLE_VETOES:
            if gname == name:
                return subject, rescue
        self.fail(f"no veto group named {name!r} - groups are "
                  f"{[g[0] for g in jr.TITLE_VETOES]}")

    REAL_VETOED = [
        ("Water/Wastewater Infrastructure Specialist", "Government of Alberta"),
        ("Building Automation System Analyst", "University of Toronto"),
        ("Building Automation Systems Engineer", "University of Toronto"),
        ("ELECTRICAL SYSTEMS ENGINEER", "City of Toronto"),
        ("Satellite Electrical Systems Engineer", "Scalian"),
    ]

    # Every one of these matched tier 3 or 4 before the veto existed.
    def test_the_five_measured_titles_are_vetoed(self):
        for title, co in self.REAL_VETOED:
            with self.subTest(title=title):
                self.assertEqual(jr.title_match(title, co), (0, None))

    def test_an_it_subject_at_the_same_employer_still_matches(self):
        """The veto names what the job is ABOUT. A real IT role at the
        Government of Alberta must survive it, or this hides jobs."""
        for title in ("Cloud Infrastructure Specialist",
                      "IT Infrastructure Specialist",
                      "Infrastructure Specialist, Azure",
                      "Linux Infrastructure Analyst"):
            with self.subTest(title=title):
                self.assertEqual(jr.title_match(title, "Government of Alberta"),
                                 (4, "devops"))

    def test_the_core_titles_are_untouched(self):
        # "Kubernetes Administrator" is NOT in this list on purpose: it is
        # tier 0 today and was tier 0 before the veto existed, because no rule
        # pairs "kubernetes" with "administrator". Asserting it here would
        # have blamed the veto for a rules gap that predates it.
        for title in ("DevOps Engineer", "Site Reliability Engineer",
                      "Infrastructure Engineer", "Cloud Engineer",
                      "Platform Engineer", "Kubernetes Engineer"):
            with self.subTest(title=title):
                self.assertTrue(jr.title_match(title, "x")[0],
                                f"{title} lost its tier to the veto")

    def test_pipeline_is_not_a_veto_word(self):
        """The single most expensive mistake available in this pattern. Civil
        engineering says "pipeline" constantly and so does CI/CD, and getting
        it wrong would silently drop every deployment and data pipeline title
        in the search."""
        for title in ("CI/CD Pipeline Engineer", "Data Pipeline Engineer",
                      "Build Pipeline Specialist"):
            with self.subTest(title=title):
                self.assertIsNone(jr.vetoed(title))

    def test_the_veto_words_hold_their_boundaries(self):
        """`land`, `rail`, `dam` and `marine` are short enough to appear inside
        unrelated words; \\b has to be doing real work here."""
        for title in ("Cloud Landing Zone Engineer", "Guardrails Engineer",
                      "Engineer, Amsterdam", "Submariner Platform Engineer"):
            with self.subTest(title=title):
                self.assertIsNone(jr.vetoed(title),
                                  f"{title} was vetoed by a substring")

    def test_bare_systems_does_not_rescue(self):
        """An earlier draft put "systems" in the rescue list and all four
        building/electrical titles survived it - a facilities title uses that
        word exactly as often as an IT one."""
        for word in ("systems", "technology", "network", "infrastructure",
                     "automation", "operations"):
            with self.subTest(word=word):
                title = f"Water {word} Engineer"
                subject, rescue = self.group("civil-infrastructure")
                self.assertTrue(subject.search(title))
                self.assertIsNone(
                    rescue.search(title),
                    f"{word!r} rescues a vetoed subject - that is how the "
                    f"four building/electrical titles survived the first draft")
                self.assertEqual(jr.title_match(title, "x"), (0, None))

    def test_a_vetoed_subject_is_not_logged_as_a_near_miss(self):
        """It is tier 0 by decision, not by accident, so it is not a miss.
        "infrastructure" is in NEAR_TECH and "specialist" is a head noun, so
        without this every vetoed title would land in the nearmiss table."""
        for title, _co in self.REAL_VETOED:
            with self.subTest(title=title):
                self.assertFalse(jr.near_miss(title))

    def test_near_miss_still_flags_a_real_one(self):
        """Control: the exclusion above must not have disabled the log."""
        # Was "Infrastructure Support Analyst" until the support-analyst
        # group shipped, which vetoes it BY DECISION - so it stopped being a
        # valid control for "the near-miss log still works".
        self.assertTrue(jr.near_miss("Infrastructure Support Specialist"))


class TestVetoGroups(unittest.TestCase):
    """The veto became a LIST of groups on 2026-10-31, because a rescue list is
    per-subject and not global.

    Two real alerts forced it: "Customer Success Platform Administrator" at
    Braze (17) and "IT Operations Analyst II" at Fivetran (24). Both would have
    been RESCUED by the civil group's rescue list, which carries "it",
    "platform" and "software" - tokens that prove a water job is really IT and
    prove nothing at all about a finance or customer-success job."""

    BUSINESS = ["Customer Success Platform Administrator",
                "Finance Systems Analyst - Integrations and Automation",
                "Senior Financial Systems Administrator (NetSuite & OneStream)",
                "HR Senior Systems Analyst",
                "SAP Systems Analyst - OpenText"]
    ANALYST = ["IT Operations Analyst II",
               "IT Operations & CMDB Analyst",
               "Business Systems Analyst",
               "Senior Endpoint Security Operations Analyst (Global Security)",
               "Network Operations Analyst"]

    def group(self, name):
        for gname, subject, rescue in jr.TITLE_VETOES:
            if gname == name:
                return subject, rescue
        self.fail(f"no veto group named {name!r}")

    def test_every_group_is_named(self):
        """The name is what makes a suppression countable instead of silent."""
        names = [g[0] for g in jr.TITLE_VETOES]
        self.assertEqual(len(names), len(set(names)), "duplicate group name")
        for name in ("civil-infrastructure", "business-function",
                     "support-analyst"):
            self.assertIn(name, names)

    def test_the_real_business_titles_are_vetoed(self):
        for title in self.BUSINESS:
            with self.subTest(title=title):
                self.assertEqual(jr.title_match(title, "x"), (0, None))

    def test_the_real_analyst_titles_are_vetoed(self):
        for title in self.ANALYST:
            with self.subTest(title=title):
                self.assertEqual(jr.title_match(title, "x"), (0, None))

    def test_vetoed_names_the_group_that_did_it(self):
        """A bool would have been enough to filter and useless to explain."""
        self.assertEqual(jr.vetoed("Customer Success Platform Administrator"),
                         "business-function")
        self.assertEqual(jr.vetoed("IT Operations Analyst II"),
                         "support-analyst")
        self.assertEqual(jr.vetoed("Water/Wastewater Infrastructure Specialist"),
                         "civil-infrastructure")
        self.assertIsNone(jr.vetoed("DevOps Engineer"))

    def test_the_civil_rescue_would_have_saved_these(self):
        """The whole argument for per-group rescue lists, asserted directly.

        If this ever fails it means the civil rescue was narrowed, and these
        two groups could then be collapsed back into one."""
        _subject, civil_rescue = self.group("civil-infrastructure")
        for title in ("Customer Success Platform Administrator",
                      "IT Operations Analyst II"):
            with self.subTest(title=title):
                self.assertTrue(
                    civil_rescue.search(title),
                    f"{title} is no longer rescued by the civil list, so the "
                    f"reason these are separate groups has gone away")

    def test_an_infra_token_still_rescues(self):
        """The groups must not swallow real work that happens to sit in a
        business domain or carry an analyst title."""
        for title in ("Salesforce DevOps Engineer",
                      "SAP Basis Administrator, Azure",
                      "Cloud Operations Analyst",
                      "DevOps Engineer / Analyst",
                      "Linux Systems Analyst"):
            with self.subTest(title=title):
                self.assertIsNone(jr.vetoed(title))

    def test_industry_words_are_not_function_words(self):
        """"clinical" and "pharmaceutical" were in the first draft of the
        business group and cost "IT Infrastructure Services 4 - Clinical
        Critical Messaging", a real infrastructure role. A DevOps job at a
        hospital is still a DevOps job - this list is what a team DOES."""
        subject, _rescue = self.group("business-function")
        for word in ("clinical", "pharmaceutical", "healthcare", "banking",
                     "insurance", "retail", "telecom"):
            with self.subTest(word=word):
                self.assertIsNone(subject.search(f"{word} platform engineer"))
        self.assertIsNone(
            jr.vetoed("IT Infrastructure Services 4 - Clinical Critical "
                      "Messaging"))

    def test_the_core_search_survives_every_group(self):
        """The canaries the loader guards with, asserted end to end."""
        for title in jr.VETO_CANARIES:
            with self.subTest(title=title):
                self.assertIsNone(jr.vetoed(title),
                                  f"{title} is the search, not a veto target")

    def test_veto_false_asks_what_the_rules_alone_would_say(self):
        """The seam the footer counter needs. Without it the sweep reported
        468 suppressions on a run that really withheld a handful, because
        most vetoed titles are tier 0 on the rules too."""
        # a rule WOULD have admitted this one - a real suppression
        self.assertEqual(jr.title_match("IT Operations Analyst II", "x"),
                         (0, None))
        self.assertTrue(
            jr.title_match("IT Operations Analyst II", "x", veto=False)[0],
            "precondition: a rule admits this, which is why it is a veto")
        # no rule would have - vetoed, but not a suppression worth counting
        for title in ("Sales Analyst", "Payroll Analyst",
                      "Water Treatment Operator"):
            with self.subTest(title=title):
                self.assertEqual(
                    jr.title_match(title, "x", veto=False), (0, None),
                    f"{title} is tier 0 on the rules alone, so counting it "
                    f"as a suppression would overstate what the veto took")

    def test_veto_true_is_the_default(self):
        """Every other caller - inbox.py, discover.py, the sweep itself - must
        keep getting the vetoed answer without passing anything."""
        self.assertEqual(jr.title_match("IT Operations Analyst II", "x"),
                         jr.title_match("IT Operations Analyst II", "x",
                                        veto=True))

    def test_a_vetoed_title_is_not_a_near_miss(self):
        """Same treatment the civil group gets: tier 0 by decision is not a
        miss, and without this the nearmiss table fills with the 72 titles
        these groups exist to remove."""
        for title in self.BUSINESS + self.ANALYST:
            with self.subTest(title=title):
                self.assertFalse(jr.near_miss(title))


# The veto LOADER's refusal cases live in selftest.py, not here. They need
# jr._title_veto(), and selftest is the one file the module-boundary check
# allows to read a private - it is the thing under test there. selftest covers
# an emptied subject, an emptied rescue, a broken regex and a missing section,
# plus an assertion that the real file still behaves.

class TestGoneDecision(unittest.TestCase):
    """verify_tracked.decide() - the rule that can delete a live job.

    A `gone` label is not cosmetic. serve.py collects state='gone' into its
    `expired` set and purge_expired.py deletes on that field, so every case
    here is a case about whether a real posting survives.
    """

    @classmethod
    def setUpClass(cls):
        cls.vt = _mod("vt_decide", "verify_tracked.py")

    def at(self, h):
        return datetime(2026, 11, 2, 8, 25, tzinfo=timezone.utc) + timedelta(hours=h)

    def test_three_misses_in_three_hours_is_not_gone(self):
        """The ElevenLabs case, which is why this function exists.

        Its Infrastructure Engineer missed seven consecutive checks and came
        back the same evening. Under the old rule it was `gone` by the third,
        and purge_expired.py deletes on that.
        """
        st, misses, fm, flaps = "open", 0, None, 0
        for i in range(7):
            st, misses, fm, flaps = self.vt.decide(
                "gone", st, misses, fm, flaps, self.at(i))
        self.assertEqual(misses, 7)
        self.assertEqual(st, "checking", "seven misses inside 7h must not delete")

    def test_misses_spanning_the_window_are_gone(self):
        st, misses, fm, flaps = "open", 0, None, 0
        for h in (0, 24, 48, 72):
            st, misses, fm, flaps = self.vt.decide(
                "gone", st, misses, fm, flaps, self.at(h))
        self.assertEqual(st, "gone")

    def test_the_hour_window_does_not_replace_the_miss_count(self):
        """One miss, however old, is still one miss."""
        st, misses, fm, flaps = self.vt.decide(
            "gone", "open", 0, None, 0, self.at(0))
        st, misses, fm, flaps = self.vt.decide(
            "gone", st, misses, fm, flaps, self.at(500))
        self.assertEqual(misses, 2)
        self.assertEqual(st, "checking")

    def test_open_resets_the_counter_and_the_clock(self):
        st, misses, fm, flaps = self.vt.decide(
            "gone", "open", 2, "2026-11-01T08:25:00+00:00", 0, self.at(0))
        st, misses, fm, flaps = self.vt.decide("open", st, misses, fm, flaps,
                                               self.at(1))
        self.assertEqual((st, misses, fm), ("open", 0, None))

    def test_coming_back_from_gone_counts_as_a_flap(self):
        _, _, _, flaps = self.vt.decide("open", "gone", 5,
                                        "2026-10-30T08:25:00+00:00", 0,
                                        self.at(0))
        self.assertEqual(flaps, 1, "a resurrection has to be recorded")

    def test_coming_back_from_checking_is_not_a_flap(self):
        """Only a posting that was actually hidden counts. A row that missed
        once and recovered is the guard working, not the guard failing."""
        _, _, _, flaps = self.vt.decide("open", "checking", 1,
                                        "2026-11-02T08:25:00+00:00", 0,
                                        self.at(1))
        self.assertEqual(flaps, 0)

    def test_unknown_changes_nothing_including_the_clock(self):
        """A board having a bad afternoon must not age its own postings
        toward deletion."""
        args = ("unknown", "checking", 2, "2026-11-01T08:25:00+00:00", 3)
        st, misses, fm, flaps = self.vt.decide(*args, self.at(400))
        self.assertEqual((st, misses, fm, flaps),
                         ("checking", 2, "2026-11-01T08:25:00+00:00", 3))

    def test_first_miss_is_the_first_one_not_the_latest(self):
        st, misses, fm, flaps = self.vt.decide(
            "gone", "open", 0, None, 0, self.at(0))
        first = fm
        for h in (1, 2, 3):
            st, misses, fm, flaps = self.vt.decide(
                "gone", st, misses, fm, flaps, self.at(h))
        self.assertEqual(fm, first, "the clock starts once and keeps running")

    def test_an_unparseable_stamp_is_not_infinitely_old(self):
        """Garbage in the column must fail toward keeping the job."""
        st, _, _, _ = self.vt.decide("gone", "checking", 9, "not-a-date", 0,
                                     self.at(0))
        self.assertEqual(st, "checking")

    def test_the_shipped_thresholds_are_still_protective(self):
        """A floor on the tuning itself. Either constant dropping to nothing
        would quietly restore the bug this function was written for."""
        self.assertGreaterEqual(self.vt.MISSES_BEFORE_GONE, 3)
        self.assertGreaterEqual(self.vt.HOURS_BEFORE_GONE, 48)



class TestBoardHealthTriage(unittest.TestCase):
    """A fetch error's remedy depends entirely on WHY it failed.

    Before 2026-11-18 board_health printed every failing board in one list
    headed "the token is probably gone, prune them". On that morning the list
    was 31 boards: 29 Workday tenants in an IP-wide Cloudflare throttle, whose
    tokens were perfect and four of which still held last_count=300, plus one
    real 404 and one long-standing 403. Following the instruction would have
    deleted the best boards on the radar.
    """

    @classmethod
    def setUpClass(cls):
        cls.bh = _mod("bhealth", "board_health.py")

    # --- the classifier -----------------------------------------------------
    def test_a_404_is_a_dead_token(self):
        self.assertEqual(self.bh.classify("HTTP 404", 404), "gone")

    def test_a_410_is_a_dead_token(self):
        self.assertEqual(self.bh.classify("HTTP 410", 410), "gone")

    def test_boardgone_is_a_dead_token(self):
        """Ashby reports a missing board inside an HTTP 200, so it arrives as a
        named exception with no status code at all."""
        self.assertEqual(self.bh.classify("BoardGone", None), "gone")

    def test_the_regression_a_429_is_not_a_dead_token(self):
        """The whole point. 29 of the 31 boards on 2026-11-18 were this."""
        self.assertEqual(self.bh.classify("HTTP 429", 429), "refused")

    def test_a_403_is_not_a_dead_token(self):
        self.assertEqual(self.bh.classify("HTTP 403", 403), "refused")

    def test_a_503_is_not_a_dead_token(self):
        self.assertEqual(self.bh.classify("HTTP 503", 503), "refused")

    def test_a_timeout_is_unclear_not_gone(self):
        """No status means no verdict. Failing toward "look" rather than
        "prune" is the safe direction for an irreversible action."""
        for name in ("TimeoutError", "URLError", "JSONDecodeError",
                     "ConnectionResetError"):
            self.assertEqual(self.bh.classify(name, None), "unclear", name)

    def test_a_healthy_last_count_does_not_veto_a_404(self):
        """classify() is deliberately code-only and takes no count.

        "It returned 22 postings yesterday, so it cannot be dead" is wrong in
        exactly the case that matters: an ATS migration leaves the old board
        404ing the morning after it last worked, which is how greenhouse/
        mindbody read when it was found."""
        import inspect
        params = inspect.signature(self.bh.classify).parameters
        self.assertEqual(list(params), ["err", "code"])

    # --- the messages, which are the part that was wrong --------------------
    def test_only_the_gone_bucket_is_ever_told_to_prune(self):
        for bucket, (_, remedy) in self.bh.TRIAGE_MSG.items():
            if bucket == "gone":
                continue
            self.assertNotIn("prune them", remedy,
                             f"{bucket} must not be told to prune")

    def test_a_refused_board_is_explicitly_told_not_to_prune(self):
        _, remedy = self.bh.TRIAGE_MSG["refused"]
        self.assertIn("do NOT prune", remedy)

    def test_every_classifier_outcome_has_a_message(self):
        """A bucket with no entry here would KeyError in the report, turning a
        monitoring run into a crash."""
        outcomes = {self.bh.classify(e, c) for e, c in
                    [("HTTP 404", 404), ("HTTP 410", 410), ("BoardGone", None),
                     ("HTTP 403", 403), ("HTTP 429", 429), ("HTTP 503", 503),
                     ("TimeoutError", None), ("HTTP 418", 418)]}
        self.assertTrue(outcomes <= set(self.bh.TRIAGE_MSG), outcomes)

    def test_the_two_code_lists_do_not_overlap(self):
        """A code in both would make the verdict depend on check order."""
        self.assertFalse(set(self.bh.GONE_CODES) & set(self.bh.REFUSED_CODES))

    def test_429_is_not_in_the_gone_list(self):
        """Stated separately from the classifier test: this is the one-line
        edit that would silently restore the whole defect."""
        self.assertNotIn(429, self.bh.GONE_CODES)
        self.assertIn(429, self.bh.REFUSED_CODES)

    # --- sample() has to carry the code out ---------------------------------
    def test_sample_keeps_the_http_status(self):
        import urllib.error
        def boom(tok):
            raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        src, name, n, err, code = self.bh.sample(("greenhouse", "x", boom))
        self.assertIsNone(n)
        self.assertEqual(code, 429)
        self.assertEqual(err, "HTTP 429")
        self.assertEqual(self.bh.classify(err, code), "refused")

    def test_sample_names_boardgone_when_there_is_no_status(self):
        def boom(tok):
            raise fc.BoardGone("ashby/maple: jobBoard is null")
        _, _, n, err, code = self.bh.sample(("ashby", "maple", boom))
        self.assertIsNone(n)
        self.assertIsNone(code)
        self.assertEqual(err, "BoardGone")
        self.assertEqual(self.bh.classify(err, code), "gone")

    def test_sample_still_reports_a_working_board(self):
        src, name, n, err, code = self.bh.sample(
            ("lever", "ok", lambda tok: [1, 2, 3]))
        self.assertEqual((n, err, code), (3, None, None))

    def test_a_non_integer_code_attribute_does_not_become_a_status(self):
        """Plenty of exceptions carry a `code` that is not an HTTP status -
        a signal number, an errno, a string. Reading one as a status could
        classify a crash as a dead token."""
        class Weird(Exception):
            code = "EPIPE"
        def boom(tok):
            raise Weird()
        _, _, _, err, code = self.bh.sample(("x", "y", boom))
        self.assertIsNone(code)
        self.assertEqual(err, "Weird")
        self.assertEqual(self.bh.classify(err, code), "unclear")


class TestRipplingAndOracleDescriptions(unittest.TestCase):
    """Both adapters were filed as "description arrives in the list" and
    neither list carries one, so every posting on 24 boards was scored on its
    title. Ten matched over three months and none was tracked."""

    def setUp(self):
        self.rp, self.orc = adapters.rippling, adapters.oracle
        self._rp, self._orc = self.rp.req, self.orc.req

    def tearDown(self):
        self.rp.req, self.orc.req = self._rp, self._orc

    def test_both_platforms_are_read_in_pass_two(self):
        self.assertIn("rippling", adapters.HYDRATORS)
        self.assertIn("oracle", adapters.HYDRATORS)

    def test_rippling_list_rows_carry_what_the_detail_call_needs(self):
        self.rp.req = lambda url: [
            {"name": "Senior SRE Developer", "uuid": "abc-1",
             "url": "https://ats.rippling.com/nesto/jobs/abc-1",
             "workLocation": {"label": "Montreal, Canada"}},
            {"name": "No id", "url": "u2", "workLocation": {"label": "X"}}]
        a, b = self.rp.fetch_rippling("nesto")
        self.assertEqual(a["hyd"], ("rippling", "nesto", "abc-1"))
        self.assertTrue(jr.will_hydrate(a))
        self.assertIsNone(b["hyd"])          # nothing to ask for, so no request
        self.assertFalse(jr.will_hydrate(b))

    def test_rippling_reads_role_and_company(self):
        seen = []

        def req(url):
            seen.append(url)
            return {"description": {"role": "<p>Run <b>Kubernetes</b></p>",
                                    "company": "<p>Terraform shop</p>"},
                    "createdOn": "2026-10-21T13:35:57-07:00"}
        self.rp.req = req
        j = {"blob": "Senior SRE Developer Montreal", "posted": "", "age": None}
        self.rp.hydrate(j, ("rippling", "nesto", "abc-1"))
        self.assertEqual(seen, ["https://api.rippling.com/platform/api/ats/v1"
                                "/board/nesto/jobs/abc-1"])
        self.assertIn("Kubernetes", j["blob"])
        self.assertIn("Terraform", j["blob"])
        self.assertTrue(j["blob"].startswith("Senior SRE Developer Montreal "))
        # createdOn is not a posting date and must not reach --max-age
        self.assertEqual((j["posted"], j["age"]), ("", None))

    def test_rippling_posting_filed_wholly_under_company_is_still_read(self):
        """nesto: `role` is a dash, the posting is under `company`."""
        self.rp.req = lambda url: {"description": {
            "role": " - ", "company": "<p>Ansible and Docker</p>"}}
        j = {"blob": "t"}
        self.rp.hydrate(j, ("rippling", "nesto", "x"))
        self.assertIn("Ansible and Docker", j["blob"])

    def test_rippling_with_no_text_raises_so_the_posting_is_held(self):
        for payload in ({}, {"description": None},
                        {"description": {"role": " - ", "company": ""}}, []):
            self.rp.req = lambda url, p=payload: p
            j = {"blob": "t"}
            with self.assertRaises(ValueError):
                self.rp.hydrate(j, ("rippling", "nesto", "x"))
            self.assertEqual(j["blob"], "t")

    def test_rippling_description_is_capped(self):
        self.rp.req = lambda url: {"description": {"role": "x" * 50000}}
        j = {"blob": "t"}
        self.rp.hydrate(j, ("rippling", "nesto", "x"))
        self.assertLessEqual(len(j["blob"]), 8002)

    def test_oracle_list_rows_carry_host_site_number_and_id(self):
        self.orc.req = lambda url: {"items": [{"requisitionList": [
            {"Id": "21699", "Title": "Senior DevOps Developer",
             "PrimaryLocation": "Burnaby, BC, Canada",
             "PostedDate": "2026-12-10"},
            {"Title": "No id"}]}]}
        a, b = self.orc.fetch_oracle({"name": "Fortinet", "host": "h.example/",
                                      "site": "CX_2001", "site_number": "N_7"})
        self.assertEqual(a["hyd"], ("oracle", "h.example", "N_7", "21699"))
        self.assertIsNone(b["hyd"])

    def test_oracle_reads_the_posting_and_not_the_employer_blurb(self):
        seen = []

        def req(url):
            seen.append(url)
            return {"items": [{
                "ExternalDescriptionStr": "<p>Build <b>CI/CD</b> pipelines</p>",
                "ExternalResponsibilitiesStr": "<ul><li>Jenkins</li></ul>",
                "ExternalQualificationsStr": None,
                "CorporateDescriptionStr": "<p>Fortinet secures the cloud</p>"}]}
        self.orc.req = req
        j = {"blob": "Senior DevOps Developer Burnaby"}
        self.orc.hydrate(j, ("oracle", "h.example", "N_7", "21699"))
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith(
            "https://h.example/hcmRestApi/resources/latest/"
            "recruitingCEJobRequisitionDetails?"))
        self.assertIn("finder=ById;Id=%2221699%22,siteNumber=N_7", seen[0])
        self.assertIn("CI/CD", j["blob"])
        self.assertIn("Jenkins", j["blob"])
        self.assertNotIn("Fortinet secures", j["blob"])

    def test_oracle_with_no_requisition_or_no_text_raises(self):
        for payload in ({}, {"items": []}, {"items": [{}]},
                        {"items": [{"CorporateDescriptionStr": "only this"}]}):
            self.orc.req = lambda url, p=payload: p
            j = {"blob": "t"}
            with self.assertRaises(ValueError):
                self.orc.hydrate(j, ("oracle", "h", "CX_1", "1"))
            self.assertEqual(j["blob"], "t")

    def test_a_failed_read_is_recorded_not_scored_as_a_bare_title(self):
        def boom(url):
            raise urllib.error.HTTPError(url, 503, "busy", {}, None)
        self.rp.req = boom
        j = fc.job("rippling", "nesto", "Senior SRE Developer", "Montreal",
                   "u", "", None, "Senior SRE Developer Montreal",
                   hyd=("rippling", "nesto", "abc-1"))
        jr.hydrate(j)
        self.assertIn("HTTPError", j["no_jd"])
        self.assertFalse(j["closed"])

    def test_every_platform_is_either_read_in_pass_two_or_declared_in_list(self):
        """A new adapter has to say which it is; selftest measures the claim."""
        self.assertEqual(set(adapters.HYDRATORS) | set(adapters.IN_LIST),
                         set(adapters.ADAPTERS))
        self.assertFalse(set(adapters.HYDRATORS) & set(adapters.IN_LIST))
        self.assertNotIn("rippling", adapters.IN_LIST)
        self.assertNotIn("oracle", adapters.IN_LIST)


class TestTaleoSearchIdAndDescriptions(unittest.TestCase):
    """2026-12-19: the search id stored in targets.json expired overnight.
    Every facet call answered 500, the adapter turned each into [], and
    Alberta Health Services read as "nothing open". Separately, the list card
    was only ever a 270-character teaser."""

    LIST = ('<div id="job_list_1"><a href="https://c.example/jobs/devops-1" '
            'class="job_link font_bold">DevOps Analyst</a>'
            '<span class="location"> Edmonton </span>'
            '<span class="category"> Information Technology </span>'
            '<p class="jlr_description">Short teaser</p></div>'
            '<div class="jPaginationHldr"></div>')
    PAGE = ('<div class="job_description"><h3>Description:</h3>'
            '<p>You will run ' + 'Kubernetes and Terraform ' * 8 + '</p>'
            '<div class="job_qualifications"><p>Ansible required</p></div>'
            '</div><div class="job_inside_info">x</div>'
            '<div id="right_bar"><a>Security jobs</a> Jenkins footer</div>')

    def setUp(self):
        self.T = adapters.taleo
        self._keep = (self.T.req, self.T.get_text)
        self.T._SID.clear()
        self.got = []

    def tearDown(self):
        self.T.req, self.T.get_text = self._keep
        self.T._SID.clear()

    def _wire(self, search_page='<a href="/ajax/jobs/777/add/category/1">',
              claim=None):
        def get_text(url):
            self.got.append(url)
            if url.endswith("/jobs/search"):
                return search_page
            if "/jobs/search/" in url:
                return self.LIST
            return self.PAGE

        def req(url):
            self.got.append(url)
            if isinstance(claim, Exception):
                raise claim
            return claim or {"Status": "OK", "UserMessage": "1",
                             "Result": "888"}
        self.T.get_text, self.T.req = get_text, req

    def _t(self, q=("category", "177")):
        return {"name": "AHS", "base": "https://c.example", "_query": q}

    def test_the_search_id_comes_from_the_site_not_the_config(self):
        self._wire()
        t = self._t()
        t["search_id"] = "146469417"         # a stale one must be ignored
        jobs = self.T.fetch_taleo(t)
        self.assertIn("https://c.example/ajax/jobs/777/add/category/177"
                      "?keywords=177", self.got)
        self.assertFalse(any("146469417" in u for u in self.got))
        self.assertEqual([j["title"] for j in jobs], ["DevOps Analyst"])

    def test_the_search_page_is_read_once_for_all_the_queries(self):
        self._wire()
        for q in (("category", "177"), ("keywords", "cloud"),
                  ("keywords", "network")):
            self.T.fetch_taleo(self._t(q))
        self.assertEqual(
            sum(u.endswith("/jobs/search") for u in self.got), 1)

    def test_a_refused_facet_call_is_an_error_not_an_empty_board(self):
        import urllib.error
        self._wire(claim=urllib.error.HTTPError("u", 500, "", {}, None))
        with self.assertRaises(urllib.error.HTTPError):
            self.T.fetch_taleo(self._t())

    def test_a_bad_status_or_missing_id_is_an_error(self):
        self._wire(claim={"Status": "ERROR"})
        with self.assertRaises(ValueError):
            self.T.fetch_taleo(self._t())
        self._wire(claim={"Status": "OK", "UserMessage": "3", "Result": ""})
        with self.assertRaises(ValueError):
            self.T.fetch_taleo(self._t())

    def test_a_search_page_with_no_id_is_an_error(self):
        self._wire(search_page="<html>redesigned</html>")
        with self.assertRaises(ValueError):
            self.T.fetch_taleo(self._t())

    def test_a_query_that_matches_nothing_is_still_just_empty(self):
        self._wire(claim={"Status": "OK", "UserMessage": "0", "Result": "9"})
        self.assertEqual(self.T.fetch_taleo(self._t()), [])

    def test_list_rows_ask_for_their_posting_page(self):
        self._wire()
        j, = self.T.fetch_taleo(self._t())
        self.assertEqual(j["hyd"], ("taleo", "https://c.example/jobs/devops-1"))
        self.assertTrue(jr.will_hydrate(j))
        self.assertIn("taleo", adapters.HYDRATORS)
        self.assertNotIn("taleo", adapters.IN_LIST)

    def test_hydrate_reads_the_posting_and_stops_where_it_ends(self):
        self._wire()
        j = {"blob": "DevOps Analyst Edmonton"}
        self.T.hydrate(j, ("taleo", "https://c.example/jobs/devops-1"))
        self.assertIn("Kubernetes and Terraform", j["blob"])
        self.assertIn("Ansible required", j["blob"])
        self.assertNotIn("Jenkins", j["blob"])       # site furniture
        self.assertNotIn("Security jobs", j["blob"])

    def test_a_posting_page_with_no_description_raises(self):
        self._wire()
        self.PAGE = "<html><div id='right_bar'>Jenkins</div></html>"
        j = {"blob": "t"}
        with self.assertRaises(ValueError):
            self.T.hydrate(j, ("taleo", "https://c.example/jobs/devops-1"))
        self.assertEqual(j["blob"], "t")


class TestHtmlDescriptions(unittest.TestCase):
    """The generic HTML board (City of Calgary) listed titles and closing
    dates and was scored on those. A target now says where the description is
    on a posting page."""

    LIST = ('<table><tr><td><a href="https://r.example/job?JobOpeningId=7">'
            'DevOps Specialist</a></td><td>Closing date: 2026/12/22</td></tr>'
            '</table>')
    PAGE = ("<div>Search Results Jenkins nav</div>"
            "<span class='ps_box-value' id=DESC$0 ><p>Run the "
            + "Kubernetes platform. " * 6 + "</p></span>"
            "<div id='winA'>label</div>"
            "<span class='ps_box-value' id=DESC$1 ><p>Terraform required</p>"
            "</span><div class='x' id='winEND'>Sign In Ansible footer</div>")
    DD = {"start": r"id=DESC\$\d+\s*>", "end": r"<div[^>]*id='winEND",
          "cookies": True}

    def setUp(self):
        self.H = adapters.html
        self._keep = (self.H.get_text, self.H._page)
        self.calls = []

    def tearDown(self):
        self.H.get_text, self.H._page = self._keep

    def _wire(self, page=None):
        self.H.get_text = lambda url, **k: self.LIST

        def _page(url, cookies, timeout=25):
            self.calls.append((url, cookies))
            return self.PAGE if page is None else page
        self.H._page = _page

    def _target(self, **kw):
        return {"name": "City", "url": "https://c.example/careers",
                "default_location": "Calgary, AB", **kw}

    def test_a_target_with_a_description_block_is_read_in_pass_two(self):
        self._wire()
        j, = self.H.fetch_html(self._target(description=self.DD))
        self.assertEqual(j["hyd"], ("html", "https://r.example/job?JobOpeningId=7",
                                    self.DD["start"], self.DD["end"], True))
        self.assertTrue(jr.will_hydrate(j))
        json.dumps(j["hyd"])                 # a held posting stores it as JSON

    def test_a_target_without_one_gets_no_request(self):
        self._wire()
        j, = self.H.fetch_html(self._target())
        self.assertIsNone(j["hyd"])
        self.assertFalse(jr.will_hydrate(j))

    def test_every_block_is_read_and_nothing_around_them(self):
        self._wire()
        j = {"blob": "DevOps Specialist Calgary"}
        self.H.hydrate(j, ("html", "u", self.DD["start"], self.DD["end"], True))
        self.assertEqual(self.calls, [("u", True)])
        self.assertIn("Kubernetes platform", j["blob"])
        self.assertIn("Terraform required", j["blob"])
        self.assertNotIn("Jenkins", j["blob"])       # before the first block
        self.assertNotIn("Ansible", j["blob"])       # after the last one
        self.assertNotIn("<", j["blob"])
        self.assertNotIn("DESC", j["blob"])          # the marker itself

    def test_no_end_marker_reads_to_the_end_of_the_page(self):
        self._wire()
        j = {"blob": "t"}
        self.H.hydrate(j, ("html", "u", self.DD["start"], "", False))
        self.assertIn("Ansible footer", j["blob"])
        self.assertEqual(self.calls, [("u", False)])

    def test_the_cookie_refusal_page_raises_so_the_posting_is_held(self):
        self._wire(page="<html>You must have cookies enabled</html>")
        j = {"blob": "t"}
        with self.assertRaises(ValueError):
            self.H.hydrate(j, ("html", "u", self.DD["start"], self.DD["end"], True))
        self.assertEqual(j["blob"], "t")

    def test_an_empty_block_raises(self):
        self._wire(page="<span id=DESC$0 ><p> </p></span><div id='winEND'>")
        with self.assertRaises(ValueError):
            self.H.hydrate({"blob": "t"}, ("html", "u", self.DD["start"],
                                           self.DD["end"], True))

    def test_a_cookie_jar_is_used_only_when_the_target_asks(self):
        self.H._page = self._keep[1]
        got = []
        self.H.get_text = lambda url, **k: got.append(url) or "plain"
        self.assertEqual(self.H._page("https://x", False), "plain")
        self.assertEqual(got, ["https://x"])

    def test_the_real_calgary_target_is_configured(self):
        with open(jr.TARGETS) as fh:
            tg = json.load(fh)
        for t in tg["html"]:
            dd = t.get("description") or {}
            self.assertTrue(dd.get("start"), t.get("name"))
            re.compile(dd["start"])
            re.compile(dd.get("end", ""))
        self.assertIn("html", adapters.HYDRATORS)
        self.assertNotIn("html", adapters.IN_LIST)
        self.assertEqual(adapters.TITLE_ONLY, {})


class TestScopedCompanyAndRemoteAbroad(unittest.TestCase):
    """Veolia: 2,465 postings, 500 read, 18 of 37 Canadian ones covered. And a
    remote role filed under a US address was dropped on its location before
    anyone read whether it was open to Canada."""

    JD_YES = ("This position is remote and can be located anywhere in North "
              "America. Kubernetes, Terraform, AWS, CI/CD, Linux.")
    JD_NO = ("Site assignments shall be in Canada and foreign countries. "
             "Kubernetes, Terraform, AWS, CI/CD, Linux.")

    def setUp(self):
        self.S = adapters.smartrecruiters
        self._req = self.S.req
        self.d = tempfile.mkdtemp()
        self.db = os.path.join(self.d, "t.sqlite3")
        self.track = os.path.join(self.d, "apps.md")
        self.pushed = []

    def tearDown(self):
        self.S.req = self._req

    # ---- the adapter -------------------------------------------------------
    def _row(self, i, country="us", remote=False):
        return {"id": str(i), "name": f"DevOps Engineer {i}",
                "releasedDate": "2026-12-18T00:00:00Z",
                "location": {"fullLocation": f"City, {country.upper()}",
                             "country": country, "remote": remote}}

    def _wire(self, pages):
        self.urls = []

        def req(url, cond=False):
            self.urls.append(url)
            for key, rows in pages.items():
                if key in url:
                    return {"content": rows, "totalFound": len(rows)}
            return {"content": [], "totalFound": 0}
        self.S.req = req

    def test_a_plain_token_is_read_exactly_as_before(self):
        self._wire({"/companies/Acme/postings?limit=100&offset=0": [self._row(1)]})
        js = self.S.fetch_smartrecruiters("Acme")
        self.assertEqual(self.urls, ["https://api.smartrecruiters.com/v1/"
                                     "companies/Acme/postings?limit=100&offset=0"])
        self.assertNotIn("remote_abroad", js[0])

    def test_a_scoped_company_is_read_by_country_and_remote(self):
        self._wire({"&country=ca": [self._row(1, "ca"), self._row(2, "ca", True)],
                    "&country=us&locationType=REMOTE": [self._row(3, "us", True)]})
        js = self.S.fetch_smartrecruiters(
            {"name": "Veolia", "countries": ["ca"], "remote_countries": ["us"]})
        self.assertEqual([u.split("offset=0")[1] for u in self.urls],
                         ["&country=ca", "&country=us&locationType=REMOTE"])
        self.assertEqual([j["url"][-1] for j in js], ["1", "2", "3"])
        self.assertEqual([bool(j.get("remote_abroad")) for j in js],
                         [False, False, True])
        self.assertEqual(js[2]["company"], "Veolia")
        self.assertEqual(js[2]["hyd"], ("smartrecruiters", "Veolia", "3"))

    def test_a_posting_in_both_lists_is_not_marked_abroad(self):
        both = self._row(1, "ca", True)
        self._wire({"&country=ca&locationType=REMOTE": [both],
                    "&country=ca": [both]})
        js = self.S.fetch_smartrecruiters(
            {"name": "V", "countries": ["ca"], "remote_countries": ["ca"]})
        self.assertEqual(len(js), 1)
        self.assertNotIn("remote_abroad", js[0])

    def test_the_scope_is_joined_to_a_plain_token_and_nothing_else(self):
        tg = {"_scope": {"smartrecruiters": {"Veolia": {"countries": ["ca"]}}}}
        self.assertEqual(jr.scoped("smartrecruiters", "Veolia", tg),
                         {"name": "Veolia", "countries": ["ca"]})
        self.assertEqual(jr.scoped("smartrecruiters", "AECOM2", tg), "AECOM2")
        self.assertEqual(jr.scoped("greenhouse", "Veolia", tg), "Veolia")
        d = {"name": "Veolia"}
        self.assertIs(jr.scoped("smartrecruiters", d, tg), d)
        self.assertEqual(jr.scoped("smartrecruiters", "Veolia", {}), "Veolia")

    def test_the_real_veolia_entry_is_scoped(self):
        with open(jr.TARGETS) as fh:
            tg = json.load(fh)
        self.assertIn("Veolia", tg["smartrecruiters"])
        self.assertEqual(jr.scoped("smartrecruiters", "Veolia", tg),
                         {"name": "Veolia", "countries": ["ca"],
                          "remote_countries": ["us"]})
        for plat, toks in tg["_scope"].items():
            for tok in toks:
                self.assertIn(tok, tg[plat], "a scope for a board not polled")

    # ---- the rule ----------------------------------------------------------
    def test_statements_that_open_a_role_to_canada(self):
        for t in (
            "This position can be based anywhere in North America",
            "This individual can work anywhere in North America.",
            "Applicants are required to be eligible to lawfully work in Canada.",
            "will not sponsor applicants for Canadian work authorization",
            "Must be authorized to work in the US or Canada",
            "This is a remote role open to candidates in the United States "
            "and Canada",
            "Work remotely from anywhere in Canada",
            "Remote within the US or Canada",
            "You must be based in Canada or willing to relocate",
            "Remote (Canada)", "Canada-based engineers welcome",
            "Capital. Location: US or Canada The role, in a nutshell:",
            "Locations: Remote, United States / Canada",
        ):
            self.assertTrue(jr.CANADA_ELIGIBLE.search(t), t)

    def test_mentions_of_canada_that_do_not(self):
        """All four are real Veolia US remote postings."""
        for t in (
            "Licensed as a Professional Engineer (PE / P.Eng. / Ing.) in a US "
            "or Canadian jurisdiction, or willingness to obtain licensure",
            "Site assignments shall be in Canada and foreign countries and "
            "may involve accommodations at remote work camps",
            "as needed within the larger West Service Region as well as "
            "within Canada and the US. Essential Functions",
            "support for multiple sites, including Bakersfield, CA, and the "
            "Edmonton, Canada, facility",
            "Our customers across Canada rely on us.",
            "Remote within the United States only.",
            "Location: Houston, TX. We also serve customers in Canada",
            "Location: Remote (US). Our allocation: Canada",
        ):
            self.assertFalse(jr.CANADA_ELIGIBLE.search(t), t)

    # ---- the pipeline ------------------------------------------------------
    def _sweep(self, jobs, jd, extra=(), cfg=None):
        tpath = os.path.join(self.d, "targets.json")
        with open(tpath, "w") as fh:
            json.dump({"fake": ["b"], "devops_vendors": [], **(cfg or {})}, fh)
        keep = (jr.DB, jr.TARGETS, sys.argv, jr.notify, jr.ntfy_topic)
        realh = dict(adapters.HYDRATORS)
        self.asked = []
        self.toks = []

        def hyd(j, kind):
            self.asked.append(j["url"])
            if isinstance(jd, Exception):
                raise jd
            j["blob"] += " " + jd
        adapters.ADAPTERS["fake"] = lambda tok: (self.toks.append(tok)
                                                or [dict(j) for j in jobs])
        adapters.HYDRATORS["fakeplat"] = hyd
        try:
            jr.DB, jr.TARGETS = self.db, tpath
            jr.ntfy_topic = lambda: "t"
            jr.notify = lambda js, tp: self.pushed.extend(js) or len(js)
            sys.argv = ["job_radar.py", "--targets", tpath, "--notify",
                        "--track", "--track-file", self.track, *extra]
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                jr.main()
            return buf.getvalue()
        finally:
            adapters.ADAPTERS.pop("fake", None)
            adapters.HYDRATORS.clear()
            adapters.HYDRATORS.update(realh)
            jr.DB, jr.TARGETS, sys.argv, jr.notify, jr.ntfy_topic = keep

    def _job(self, abroad=True, loc="Remote - Boulder, CO, United States"):
        j = fc.job("fake", "Acme", "DevOps Engineer II", loc, "https://x/1",
                   age=1, hyd=("fakeplat", "a", 1))
        if abroad:
            j["remote_abroad"] = True
        return j

    def _count(self, table):
        c = sqlite3.connect(self.db)
        try:
            return c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        finally:
            c.close()

    def test_a_us_remote_role_open_to_canada_is_shown_as_na_remote(self):
        out = self._sweep([self._job()], self.JD_YES)
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(self.pushed[0]["bucket"], "NA-REMOTE")
        self.assertEqual(self.pushed[0]["arrangement"], "remote")
        self.assertIn("1 shown", out)
        self.assertNotIn("not open to Canada", out)
        self.assertEqual(self._count("seen"), 1)

    def test_one_that_only_mentions_canada_is_dropped_and_counted(self):
        out = self._sweep([self._job()], self.JD_NO)
        self.assertEqual(self.pushed, [])
        self.assertIn("0 shown", out)
        self.assertIn("1 remote abroad, not open to Canada", out)
        self.assertNotIn("Locations", out)        # not the other geo counter
        self.assertEqual(self.asked, ["https://x/1"])

    def test_an_unread_description_decides_nothing_and_holds_nothing(self):
        import urllib.error
        self._sweep([self._job()],
                    urllib.error.HTTPError("u", 429, "", {}, io.BytesIO(b"")))
        self.assertEqual(self.pushed, [])
        self.assertEqual((self._count("seen"), self._count("pending_jd"),
                          self._count("abroad_no")), (0, 0, 0))
        out = self._sweep([self._job()], urllib.error.HTTPError(
            "u", 429, "", {}, io.BytesIO(b"")))
        self.assertEqual(self.asked, ["https://x/1"])      # asked again
        self.assertIn("1 remote abroad, description unread", out)
        self.assertNotIn("not open to Canada", out)
        self.assertNotIn("Locations", out)        # not the other geo counter

    def test_any_board_us_remote_posting_is_read_without_a_mark(self):
        """Widened 2026-12-19: 37 such postings across every board, one of
        them (Chainguard, "Location: US or Canada") open to Canada."""
        for loc in ("Remote - Boulder, CO, United States",
                    "United States - Remote", "Remote; Remote United States"):
            self.pushed.clear()
            if os.path.exists(self.db):
                os.remove(self.db)
            self._sweep([self._job(abroad=False, loc=loc)],
                        "Location: US or Canada. Kubernetes, Terraform, AWS.")
            self.assertEqual([j["bucket"] for j in self.pushed], ["NA-REMOTE"],
                             loc)

    def test_what_is_still_dropped_unread(self):
        """Onsite US, remote in another country, and remote with no country:
        the last was measured (18 read, none open to Canada)."""
        for loc in ("Boulder, CO, United States", "Remote - Germany",
                    "Remote", "UK - Remote"):
            out = self._sweep([self._job(abroad=False, loc=loc)], self.JD_YES)
            self.assertEqual((self.pushed, self.asked), ([], []), loc)
            self.assertNotIn("remote abroad", out)

    def test_a_no_is_remembered_and_not_fetched_again(self):
        self._sweep([self._job()], self.JD_NO)
        self.assertEqual(self._count("abroad_no"), 1)
        self.assertEqual(self._count("seen"), 0)     # never shown: not `seen`
        out = self._sweep([self._job()], self.JD_YES)
        self.assertEqual((self.asked, self.pushed), ([], []))
        self.assertIn("1 remote abroad, already checked", out)
        self.assertNotIn("not open to Canada", out)

    def test_a_remembered_no_does_not_hide_a_posting_refiled_in_canada(self):
        self._sweep([self._job()], self.JD_NO)
        other = self._job()
        other["url"] = "https://x/2"          # keeps the known-check active
        self._sweep([self._job(loc="Remote - Toronto, ON, Canada"), other],
                    self.JD_NO)
        self.assertEqual([(j["url"], j["bucket"]) for j in self.pushed],
                         [("https://x/1", "CA")])

    def test_a_remembered_no_is_asked_again_after_the_recheck_window(self):
        self._sweep([self._job()], self.JD_NO)
        old = (datetime.now(timezone.utc)
               - timedelta(days=jr.ABROAD_RECHECK_DAYS + 1)).isoformat()
        c = sqlite3.connect(self.db)
        c.execute("UPDATE abroad_no SET decided=?", (old,))
        c.commit()
        c.close()
        self._sweep([self._job()], self.JD_YES)      # the posting was edited
        self.assertEqual(len(self.pushed), 1)

    def test_decided_abroad_honours_the_window_and_survives_no_database(self):
        keep = jr.DB
        try:
            jr.DB = os.path.join(self.d, "missing.sqlite3")
            self.assertEqual(jr.decided_abroad(), set())
            jr.DB = self.db
            c = jr.db()
            now = datetime.now(timezone.utc)
            for u, days in (("in", jr.ABROAD_RECHECK_DAYS - 1),
                            ("out", jr.ABROAD_RECHECK_DAYS + 1)):
                c.execute("INSERT INTO abroad_no VALUES(?,?,?,?)", (
                    u, "t", "c",
                    (now - timedelta(days=days)).isoformat(timespec="seconds")))
            c.commit()
            c.close()
            self.assertEqual(jr.decided_abroad(), {"in"})
        finally:
            jr.DB = keep

    def test_a_reporting_run_remembers_nothing(self):
        out = self._sweep([self._job()], self.JD_NO,
                          extra=("--all", "--no-claim"))
        self.assertIn("1 remote abroad, not open to Canada", out)
        self.assertEqual(self._count("abroad_no"), 0)

    def test_a_sweep_that_does_not_want_na_remote_does_not_read_them(self):
        self._sweep([self._job()], self.JD_YES, extra=("--bucket", "CA"))
        self.assertEqual((self.pushed, self.asked), ([], []))

    def test_the_sweep_hands_the_adapter_the_scoped_target(self):
        self._sweep([], self.JD_YES,
                    cfg={"_scope": {"fake": {"b": {"countries": ["ca"]}}}})
        self.assertEqual(self.toks, [{"name": "b", "countries": ["ca"]}])
        self._sweep([], self.JD_YES)
        self.assertEqual(self.toks, ["b"])

    def test_a_marked_posting_that_is_canadian_anyway_is_untouched(self):
        self._sweep([self._job(loc="Remote - Toronto, ON, Canada")], self.JD_NO)
        self.assertEqual(len(self.pushed), 1)
        self.assertEqual(self.pushed[0]["bucket"], "CA")


class TestAshbyMissingBoard(unittest.TestCase):
    """Ashby answers HTTP 200 for a board that does not exist.

    `jobBoard: null` means no such board; `jobBoard: {jobPostings: []}` means a
    real board with nothing open. targets.json's _confluent_note has recorded
    that distinction since October, but the adapter collapsed both to [] - so
    when ashby/maple vanished on 2026-11-14 it was filed as "used to return 14,
    now 0", a regression to investigate, rather than a token to repoint. It was
    found by hand four days later.
    """

    def setUp(self):
        self.ab = adapters.ashby
        self._req = self.ab.req
        self._wait = self.ab.wait
        self.ab.wait = lambda: None          # no 0.8s sleep in a unit test

    def tearDown(self):
        self.ab.req = self._req
        self.ab.wait = self._wait

    def test_a_null_jobboard_raises_boardgone(self):
        self.ab.req = lambda *a, **k: {"data": {"jobBoard": None}}
        with self.assertRaises(fc.BoardGone):
            self.ab.fetch_ashby("maple")

    def test_an_empty_board_is_not_boardgone(self):
        """greenhouse/confluent is deliberately empty and must stay quiet."""
        self.ab.req = lambda *a, **k: {"data": {"jobBoard": {"jobPostings": []}}}
        self.assertEqual(self.ab.fetch_ashby("confluent"), [])

    def test_a_graphql_error_is_not_reported_as_a_missing_board(self):
        """`data: null` means the QUERY failed - a bug in our own query, which
        is what zeroed every Ashby board when publishedDate was asked for at
        board level. It must be loud, but it must not say the board is gone."""
        self.ab.req = lambda *a, **k: {
            "data": None, "errors": [{"message": "Cannot query publishedDate"}]}
        with self.assertRaises(Exception) as cm:
            self.ab.fetch_ashby("anything")
        self.assertNotIsInstance(cm.exception, fc.BoardGone)
        self.assertIn("GraphQL", str(cm.exception))

    def test_a_live_board_still_parses(self):
        self.ab.req = lambda *a, **k: {"data": {"jobBoard": {"jobPostings": [
            {"id": "abc", "title": "SRE", "locationName": "Toronto",
             "secondaryLocations": [{"locationName": "Remote"}]}]}}}
        out = self.ab.fetch_ashby("sophos")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["title"], "SRE")
        self.assertIn("Toronto", out[0]["location"])
        self.assertIn("Remote", out[0]["location"])

    def test_boardgone_is_exported_for_other_adapters(self):
        """Any platform that can report a missing board inside a 200 should
        raise this, so it belongs to fetchcore rather than to one adapter.

        __all__ is read from the SOURCE here, not as fc.__all__. The boundary
        check in selftest.py walks this file's AST and rejects any cross-module
        read of a name that is not itself in the target's __all__ - and
        "__all__" is not in __all__, so touching the attribute failed that
        check on the first attempt. Reading the text asserts the same thing
        without claiming an export that does not exist.
        """
        with open(os.path.join(HERE, "fetchcore.py")) as fh:
            src = fh.read()
        declared = re.search(r"__all__ = \[(.*?)\]", src, re.S).group(1)
        self.assertIn('"BoardGone"', declared)
        self.assertTrue(issubclass(fc.BoardGone, Exception))


class TestRepointedBoards(unittest.TestCase):
    """The three ATS migrations found on 2026-11-18.

    All three had sat returning zero for days. A board that moves platform is
    invisible to every check here - the old token still answers, just with
    nothing in it - so these are pinned by name to make a careless revert fail
    rather than go quiet.
    """

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "targets.json")) as fh:
            cls.tg = json.load(fh)

    def test_sophos_moved_from_lever_to_ashby(self):
        self.assertIn("sophos", self.tg["ashby"])
        self.assertNotIn("sophos", self.tg["lever"])

    def test_mindbody_moved_from_greenhouse_to_ashby(self):
        self.assertIn("mindbody", self.tg["ashby"])
        self.assertNotIn("mindbody", self.tg["greenhouse"])

    def test_maple_moved_from_ashby_to_lever_under_a_new_token(self):
        """The token changed too: maple -> getmaple."""
        self.assertIn("getmaple", self.tg["lever"])
        self.assertNotIn("maple", self.tg["ashby"])

    def test_sophos_is_still_a_devops_vendor(self):
        """devops_vendors is a scoring list, not a board list - repointing the
        board must not have disturbed the +4 vendor bonus."""
        self.assertIn("sophos", self.tg["devops_vendors"])

    def test_no_platform_lists_the_same_token_twice(self):
        """Within one platform a repeated token is double-polling: two fetches
        per sweep for one board, two identical result sets into the dedupe.

        Scoped PER PLATFORM on purpose. The first version of this test asserted
        no token appeared on two different platforms, on the theory that a
        board left behind after a migration would show up that way - and it
        failed on four live pairs that are simply different companies sharing a
        name. greenhouse/d2l is Desire2Learn in Kitchener, Ontario; lever/d2l
        is an unrelated San Francisco company. Same for orchard (greenhouse +
        ashby), porter and super (greenhouse + lever): all eight boards return
        postings and none of them is stale. ATS tokens are namespaced by
        platform, so a collision across two of them carries no information.
        """
        import collections
        for src in adapters.ADAPTERS:
            toks = [t for t in self.tg.get(src, []) if isinstance(t, str)]
            dupes = {t: n for t, n in collections.Counter(toks).items() if n > 1}
            self.assertEqual(dupes, {}, f"{src} lists a token twice: {dupes}")


class TestBoardHealthOnAFreshDatabase(unittest.TestCase):
    """board_health has to survive a database it creates itself.

    Both bugs here were invisible on the live DB and fatal anywhere else, and
    both were found on 2026-11-18 by pointing this test at a temp file:

      * db()'s CREATE TABLE never learned about the `errors` column, which had
        been added to the live table by hand. The next query died with
        "no such column: errors".
      * the sweeps query was unguarded, so a database whose poller has never
        run crashed instead of printing "has the poller run?" - the exact case
        that message exists for.
    """

    def setUp(self):
        self.bh = _mod("bhealth_fresh", "board_health.py")
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "fresh.sqlite3")
        self.tgt = os.path.join(self.tmp, "targets.json")
        # _mod gives a fresh board_health, but `bh.jr` and `bh.adapters` are
        # the SAME module objects every other test in this file uses - they
        # come out of sys.modules. Writing to them without restoring pointed
        # job_radar at a temp database and replaced ADAPTERS wholesale, which
        # failed 12 unrelated tests the first time this class was written.
        self._saved = (self.bh.jr.DB, self.bh.jr.TARGETS,
                       self.bh.jr.ntfy_topic, self.bh.jr.notify,
                       self.bh.adapters.ADAPTERS)
        self.bh.jr.DB = self.db
        self.bh.jr.TARGETS = self.tgt

    def tearDown(self):
        (self.bh.jr.DB, self.bh.jr.TARGETS, self.bh.jr.ntfy_topic,
         self.bh.jr.notify, self.bh.adapters.ADAPTERS) = self._saved

    def _cols(self):
        c = sqlite3.connect(self.db)
        try:
            return [r[1] for r in c.execute("PRAGMA table_info(board_health)")]
        finally:
            c.close()

    def test_a_database_it_creates_has_the_errors_column(self):
        self.bh.db().close()
        self.assertIn("errors", self._cols())

    def test_a_legacy_table_gets_the_column_added(self):
        """CREATE TABLE IF NOT EXISTS does nothing to a table that is already
        there, so a DB made before the column existed needs the ALTER."""
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE board_health(board TEXT PRIMARY KEY, platform "
                  "TEXT, last_count INTEGER, best_count INTEGER, "
                  "zeroes INTEGER DEFAULT 0, checked TEXT)")
        c.commit()
        c.close()
        self.assertNotIn("errors", self._cols())
        self.bh.db().close()
        self.assertIn("errors", self._cols())

    def test_the_migration_is_idempotent(self):
        """Every run after the first re-issues the ALTER and must not care."""
        for _ in range(3):
            self.bh.db().close()
        self.assertEqual(self._cols().count("errors"), 1)

    def _seed(self, keys):
        c = self.bh.db()
        c.executemany("INSERT INTO board_health(board,platform,last_count,"
                      "best_count,zeroes,checked,errors) VALUES(?,?,0,9,0,'x',5)",
                      [(k, k.split("/")[0]) for k in keys])
        c.commit()
        c.close()

    def _boards(self):
        c = sqlite3.connect(self.db)
        try:
            return sorted(b for (b,) in c.execute("SELECT board FROM board_health"))
        finally:
            c.close()

    def _prune(self, tg):
        self.bh.adapters.ADAPTERS = {"greenhouse": None, "oracle": None,
                                     "workday": None}
        c = self.bh.db()
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                return self.bh.prune(c, tg), out.getvalue()
        finally:
            c.close()

    def test_a_board_taken_out_of_targets_is_forgotten(self):
        """2026-12-19: seven boards removed on the 16th were still reported
        as not answering, because rows were only ever added."""
        self._seed(["greenhouse/kept", "greenhouse/cribl", "oracle/Fortinet",
                    "workday/BMO"])
        gone, out = self._prune({"greenhouse": ["kept"],
                                 "oracle": [{"name": "Fortinet", "host": "h"}],
                                 "workday": [{"name": "BMO"}],
                                 "_paused": {"workday": "2027-01-01T00:00:00Z"}})
        self.assertEqual(gone, ["greenhouse/cribl"])
        # a named target and a paused platform are still configured: kept
        self.assertEqual(self._boards(), ["greenhouse/kept", "oracle/Fortinet",
                                          "workday/BMO"])
        self.assertIn("greenhouse/cribl", out)

    def test_nothing_to_forget_is_silent(self):
        self._seed(["greenhouse/kept"])
        self.assertEqual(self._prune({"greenhouse": ["kept"]}), ([], ""))

    def test_a_gutted_targets_file_does_not_take_the_history_with_it(self):
        keys = [f"greenhouse/b{i}" for i in range(self.bh.PRUNE_LIMIT + 1)]
        self._seed(keys + ["greenhouse/kept"])
        gone, out = self._prune({"greenhouse": ["kept"]})
        self.assertEqual(gone, [])
        self.assertEqual(len(self._boards()), len(keys) + 1)
        self.assertIn("nothing removed", out)
        # and an empty config removes nothing either, however few rows
        c = sqlite3.connect(self.db)
        c.execute("DELETE FROM board_health WHERE board != 'greenhouse/kept'")
        c.commit()
        c.close()
        gone, out = self._prune({})
        self.assertEqual(gone, [])
        self.assertEqual(self._boards(), ["greenhouse/kept"])

    def test_exactly_the_limit_is_still_a_tidy_up(self):
        keys = [f"greenhouse/b{i}" for i in range(self.bh.PRUNE_LIMIT)]
        self._seed(keys + ["greenhouse/kept"])
        gone, _ = self._prune({"greenhouse": ["kept"]})
        self.assertEqual(len(gone), self.bh.PRUNE_LIMIT)
        self.assertEqual(self._boards(), ["greenhouse/kept"])

    def test_the_health_run_prunes_and_prune_alone_samples_nothing(self):
        self._seed(["greenhouse/ok", "greenhouse/removed"])
        with open(self.tgt, "w") as fh:
            json.dump({"greenhouse": ["ok"]}, fh)
        asked = []
        self.bh.adapters.ADAPTERS = {
            "greenhouse": lambda tok: asked.append(tok) or [1]}
        sys.argv = ["board_health.py", "--prune"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.bh.main(), 0)
        self.assertEqual((self._boards(), asked), (["greenhouse/ok"], []))
        # a normal run forgets too, then samples what is left
        self._seed(["greenhouse/removed"])
        self.bh.jr.ntfy_topic = lambda: None
        sys.argv = ["board_health.py", "--workers", "1"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.bh.main()
        self.assertEqual((self._boards(), asked), (["greenhouse/ok"], ["ok"]))

    def test_a_board_not_asked_keeps_its_counters(self):
        """The host asked for quiet, so the board was never asked. That says
        nothing about the board: three such mornings must not add up to a
        "dead board" alert."""
        self._seed(["greenhouse/ok"])
        with open(self.tgt, "w") as fh:
            json.dump({"greenhouse": ["ok"]}, fh)
        c = sqlite3.connect(self.db)
        before = c.execute("SELECT * FROM board_health").fetchall()
        c.close()

        def quiet(tok):
            raise fc.BackingOff("boards-api.greenhouse.io", time.time() + 600,
                                "HTTP 429, Retry-After 600s")
        self.bh.adapters.ADAPTERS = {"greenhouse": quiet}
        self.bh.jr.ntfy_topic = lambda: None
        sys.argv = ["board_health.py", "--workers", "1"]
        for _ in range(self.bh.ERRORS_BEFORE_ALERT + 1):
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(self.bh.main(), 0)
        out = buf.getvalue()
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute("SELECT * FROM board_health").fetchall(),
                         before)
        c.close()
        self.assertIn("greenhouse: 1 boards NOT sampled", out)
        self.assertIn("sampled 0 boards · 0 fetch errors", out)
        self.assertEqual(self.bh.sample(("greenhouse", "ok", quiet)),
                         ("greenhouse", "ok", None, self.bh.NOT_ASKED, None))

    def test_a_missing_sweeps_table_reports_rather_than_crashes(self):
        with open(self.tgt, "w") as fh:
            json.dump({"greenhouse": ["ok"]}, fh)
        self.bh.jr.ntfy_topic = lambda: None
        self.bh.adapters.ADAPTERS = {"greenhouse": lambda tok: [1, 2]}
        out = io.StringIO()
        sys.argv = ["board_health.py", "--workers", "1"]
        with contextlib.redirect_stdout(out):
            rc = self.bh.main()
        self.assertEqual(rc, 0)
        self.assertIn("has the poller run?", out.getvalue())


class TestBoardHealthReportSeparatesRemedies(unittest.TestCase):
    """End to end over the real main(), replaying 2026-11-18.

    A throttled platform, two genuinely dead tokens and one timeout must come
    out as three blocks with three different instructions, and the push must
    name them separately - not as one number, which is what "31 failing to
    fetch" was.
    """

    @classmethod
    def setUpClass(cls):
        import urllib.error
        bh = _mod("bhealth_e2e", "board_health.py")
        cls.bh = bh
        # Same shared-singleton trap as the class above; see its setUp.
        cls._saved = (bh.jr.DB, bh.jr.TARGETS, bh.jr.ntfy_topic, bh.jr.notify,
                      bh.adapters.ADAPTERS)
        cls.tmp = tempfile.mkdtemp()
        bh.jr.DB = os.path.join(cls.tmp, "t.sqlite3")
        bh.jr.TARGETS = os.path.join(cls.tmp, "targets.json")
        with open(bh.jr.TARGETS, "w") as fh:
            json.dump({"workday": [{"name": n, "tenant": "t", "cluster": "wd3",
                                    "site": "s"} for n in
                                   ("RBC", "BMO", "TD Bank", "CIBC")],
                       "greenhouse": ["mindbody", "healthy"],
                       "ashby": ["maple"], "lever": ["flaky"]}, fh)
        cls.pushed = []
        bh.jr.ntfy_topic = lambda: "fake"
        bh.jr.notify = lambda jobs, topic: cls.pushed.append(jobs[0]["title"])

        def fake(src, tok):
            name = tok.get("name") if isinstance(tok, dict) else tok
            if src == "workday":
                raise urllib.error.HTTPError("u", 429, "Too Many", {}, None)
            if name == "mindbody":
                raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)
            if name == "maple":
                raise fc.BoardGone("ashby/maple: jobBoard is null")
            if name == "flaky":
                raise TimeoutError("timed out")
            return [1] * 22
        bh.adapters.ADAPTERS = {s: (lambda t, _s=s: fake(_s, t))
                                for s in ("workday", "greenhouse", "ashby",
                                          "lever")}
        # Three runs so each error crosses ERRORS_BEFORE_ALERT, as it did live.
        out = io.StringIO()
        for _ in range(bh.ERRORS_BEFORE_ALERT):
            sys.argv = ["board_health.py", "--notify", "--workers", "4"]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                bh.main()
        cls.report = out.getvalue()

    @classmethod
    def tearDownClass(cls):
        (cls.bh.jr.DB, cls.bh.jr.TARGETS, cls.bh.jr.ntfy_topic,
         cls.bh.jr.notify, cls.bh.adapters.ADAPTERS) = cls._saved

    def test_the_four_workday_tenants_are_in_the_refused_block(self):
        block = self.report.split("REFUSING us")[1].split("!!")[0]
        for name in ("RBC", "BMO", "TD Bank", "CIBC"):
            self.assertIn(name, block, name)

    def test_the_regression_no_workday_tenant_is_told_to_be_pruned(self):
        """The one that matters. On 2026-11-18 RBC, BMO, TD Bank and CIBC were
        each printed under "the token is probably gone, prune them" while
        holding last_count=300."""
        gone = self.report.split("the token is gone")[1].split("!!")[0]
        for name in ("RBC", "BMO", "TD Bank", "CIBC"):
            self.assertNotIn(name, gone, f"{name} must never be a prune target")

    def test_the_two_real_dead_tokens_are_in_the_gone_block(self):
        gone = self.report.split("the token is gone")[1].split("!!")[0]
        self.assertIn("greenhouse/mindbody", gone)
        self.assertIn("ashby/maple", gone)

    def test_the_timeout_is_neither_gone_nor_refused(self):
        unclear = self.report.split("unclear reason")[1]
        self.assertIn("lever/flaky", unclear)
        gone = self.report.split("the token is gone")[1].split("!!")[0]
        self.assertNotIn("lever/flaky", gone)

    def test_the_platform_breakdown_names_the_single_cause(self):
        """The line that would have made 2026-11-18 obvious at a glance: the
        roster was capped at 12 of 31 and never said they were one platform."""
        self.assertIn("workday x4", self.report)

    def test_the_push_counts_the_buckets_separately(self):
        title = self.pushed[-1]
        self.assertIn("2 tokens gone", title)
        self.assertIn("4 boards refusing us", title)
        self.assertIn("1 failing, cause unclear", title)

    def test_the_push_does_not_lump_them_into_one_number(self):
        self.assertNotIn("7 failing to fetch", self.pushed[-1])

    def test_the_healthy_board_is_not_mentioned_at_all(self):
        self.assertNotIn("greenhouse/healthy", self.report)


class TestPausedSources(unittest.TestCase):
    """A platform pause is a deadline, and the direction it fails matters.

    Workday was paused on 2026-11-18 after Cloudflare refused every request
    since the 15th: the fast lane had already been removed (0 429s across 7
    runs) while the 30-minute lane still sent ~12,000 requests a day that all
    came back 429.

    Deleting the platform and putting it back later was the alternative, and
    "later" is a person remembering. A radar quietly missing 50 boards looks
    exactly like a radar that is fine.
    """

    def at(self, iso):
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))

    def test_a_future_expiry_is_in_force(self):
        live, probs = jr.paused_sources(
            {"_paused": {"workday": "2026-11-20T13:30:00Z"}},
            self.at("2026-11-18T13:37:00Z"))
        self.assertEqual(live, {"workday": "2026-11-20T13:30:00Z"})
        self.assertEqual(probs, [])

    def test_the_whole_design_a_past_expiry_resumes_by_itself(self):
        """Nothing has to be run, edited or remembered for polling to come
        back. This is the single property the mechanism exists for."""
        live, probs = jr.paused_sources(
            {"_paused": {"workday": "2026-11-20T13:30:00Z"}},
            self.at("2026-11-20T13:31:00Z"))
        self.assertEqual(live, {})
        self.assertEqual(probs, [])

    def test_the_boundary_is_not_off_by_one_run(self):
        """One minute before, paused; one minute after, polled."""
        cfg = {"_paused": {"workday": "2026-11-20T13:30:00Z"}}
        self.assertIn("workday", jr.paused_sources(
            cfg, self.at("2026-11-20T13:29:00Z"))[0])
        self.assertNotIn("workday", jr.paused_sources(
            cfg, self.at("2026-11-20T13:30:01Z"))[0])

    def test_no_pause_block_at_all_is_not_an_error(self):
        self.assertEqual(jr.paused_sources({}), ({}, []))
        self.assertEqual(jr.paused_sources({"_paused": {}}), ({}, []))

    def test_underscore_keys_are_prose_not_platforms(self):
        """targets.json documents itself with _comment, _sf_note and friends
        throughout, and the convention holds inside this block. The first
        version read _note as a platform and complained on every single run -
        a false alarm in the one register that has to stay credible."""
        live, probs = jr.paused_sources(
            {"_paused": {"_note": "why this is here",
                         "workday": "2099-01-01T00:00:00Z"}})
        self.assertEqual(list(live), ["workday"])
        self.assertEqual(probs, [])

    # --- which way it fails ------------------------------------------------
    def test_an_unreadable_expiry_polls_rather_than_pauses(self):
        """The load-bearing direction. Treating a typo as "paused" would blind
        50 boards for as long as nobody noticed - exactly the outcome this
        mechanism was built to prevent."""
        for bad in ("soon", "", "2026-13-45T99:00:00Z", "tomorrow"):
            live, probs = jr.paused_sources({"_paused": {"workday": bad}})
            self.assertEqual(live, {}, f"{bad!r} must not pause anything")
            self.assertTrue(probs, f"{bad!r} must complain")
            self.assertIn("NOT paused", probs[0])

    def test_a_naive_timestamp_polls_rather_than_pauses(self):
        """No timezone means the instant is ambiguous by up to a day. Guessing
        UTC would be a silent six-hour error on a 48h pause."""
        live, probs = jr.paused_sources(
            {"_paused": {"workday": "2099-01-01T00:00:00"}})
        self.assertEqual(live, {})
        self.assertIn("no timezone", probs[0])

    def test_a_non_string_expiry_polls_rather_than_pauses(self):
        live, probs = jr.paused_sources({"_paused": {"workday": 48}})
        self.assertEqual(live, {})
        self.assertIn("NOT paused", probs[0])

    def test_a_list_instead_of_an_object_pauses_nothing(self):
        """`"_paused": ["workday"]` is the natural wrong guess at the format,
        and it must not read as a pause with no expiry at all."""
        live, probs = jr.paused_sources({"_paused": ["workday"]})
        self.assertEqual(live, {})
        self.assertTrue(probs)

    def test_one_bad_entry_does_not_hide_a_good_one(self):
        live, probs = jr.paused_sources(
            {"_paused": {"workday": "2099-01-01T00:00:00Z", "lever": "junk"}})
        self.assertEqual(list(live), ["workday"])
        self.assertEqual(len(probs), 1)

    def test_it_is_exported(self):
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            declared = re.search(r"__all__ = \[(.*?)\n\]", fh.read(), re.S).group(1)
        self.assertIn('"paused_sources"', declared)
        self.assertIn('"PAUSE_KEY"', declared)


class TestPlatformPauseIsWiredUp(unittest.TestCase):
    """The helper being correct is not the same as the lanes honouring it.

    Each of these pins one call site, because a pause that only one lane
    respects is worse than none: the sweep stops polling while board_health
    keeps hammering the same host and walking its error counter toward an
    alert about boards nobody is polling.

    Two tests used to live here that asserted the LIVE config had Workday
    paused, written to fail the moment the pause lifted so that taking them
    out would be a decision rather than a line quietly rotting. They did
    their job: the pause expired by itself at 2026-11-20T13:30Z and the suite
    went red on the 21st. They are gone, and the pause machinery stays, both
    because it will be needed again and because what the pause MEASURED is
    worth keeping:

        Nov 19  26 runs      0 429s   (paused)
        Nov 20  26 runs  10,856 429s  (pause expired 13:30Z)

    The refusals came back on the first run, at the same rate. So the block
    is not a volume bucket that refills with time - probing on 2026-11-21
    found `cf-mitigated: challenge` on a single isolated request, i.e. a
    Cloudflare bot challenge delivered as a 429, which no amount of pacing or
    waiting will clear. A pause was the right instrument for a throttle and
    is the wrong one for this.
    """

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "targets.json")) as fh:
            cls.tg = json.load(fh)

    def test_nothing_is_paused_by_accident(self):
        """Not "nothing is paused" - a pause is legitimate. But it must be
        well-formed, because a malformed one polls instead of pausing and the
        only sign is a complaint nobody reads."""
        live, probs = jr.paused_sources(self.tg)
        self.assertEqual(probs, [], f"_paused is malformed: {probs}")

    def test_any_live_pause_is_time_boxed(self):
        """Whatever is paused, it expires on its own. An indefinite pause is
        a deletion wearing the costume of a pause."""
        live, _ = jr.paused_sources(self.tg)
        for src, until in live.items():
            when = datetime.fromisoformat(until.replace("Z", "+00:00"))
            days = (when - datetime.now(timezone.utc)).total_seconds() / 86400.0
            self.assertLess(days, 14, f"{src} paused {days:.0f} days out")

    def test_the_boards_are_still_in_targets(self):
        """A pause must not be implemented by deleting the board list - the
        50 tenants, their clusters and their sites are not re-derivable."""
        self.assertGreaterEqual(len(self.tg["workday"]), 50)

    def test_the_sweep_skips_a_paused_platform(self):
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            src = fh.read()
        self.assertIn("paused, pause_problems = paused_sources(tg)", src)
        self.assertRegex(src, r"if src in paused:\s*\n(\s*#.*\n)*\s*"
                              r"pause_skipped\[src\] = len\(tg\.get\(src, \[\]\)\)")

    def test_the_sweep_footer_announces_it(self):
        """An unannounced suppression is indistinguishable from a bug."""
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            src = fh.read()
        self.assertIn("Platforms paused", src)
        self.assertIn("were NOT polled", src)

    def test_board_health_skips_a_paused_platform(self):
        with open(os.path.join(HERE, "board_health.py")) as fh:
            src = fh.read()
        self.assertIn("if src not in paused", src)
        self.assertIn("PAUSED until", src)

    def test_morning_check_reports_it(self):
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            src = fh.read()
        self.assertIn("platforms deliberately paused", src)
        self.assertIn("paused_sources", src)

    def test_selftest_bounds_it(self):
        with open(os.path.join(HERE, "selftest.py")) as fh:
            src = fh.read()
        self.assertIn("well-formed and time-boxed", src)
        self.assertIn("MAX_PAUSE_DAYS", src)


class TestWatchdogAlertKey(unittest.TestCase):
    """One unchanged problem must produce one alert per REALERT_HOURS.

    The watchdog suppresses a repeat by hashing its problem list. That held
    only while every problem was stable prose; check 5's message carries live
    counters, and on 2026-11-18 they moved between runs:

      07:17  "462 429s in one daily run ... 462 in the daily lane today"  push
      07:33  (identical text)                                             held
      07:48  "488 429s in one daily run ... 950 in the daily lane today"  push

    Three pushes for one condition nobody had fixed. A channel that cries
    every 15 minutes about something already known stops being read, and the
    cost lands on the NEXT real alert.

    These tests run the script's own normalisation rather than a copy of it,
    so the two cannot drift: whatever the script does, the property asserted
    is that these messages collapse and unrelated ones do not.
    """

    # The two messages that were actually pushed, verbatim from journalctl.
    M1 = ("Radar rate-limited: 462 429s in one daily run on 2026-11-18, 462 "
          "in the daily lane today. Worst board: workday/Accenture. "
          "Lower WD_TENANT_BURST in adapters/workday.py.")
    M2 = ("Radar rate-limited: 488 429s in one daily run on 2026-11-18, 950 "
          "in the daily lane today. Worst board: workday/Accenture. "
          "Lower WD_TENANT_BURST in adapters/workday.py.")

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "watchdog.sh")) as fh:
            cls.src = fh.read()
        m = re.search(r"^key=\$\(printf '%s\\n' \"\$\{problems\[@\]\}\" \| (.*?) \| md5sum",
                      cls.src, re.M)
        assert m, "could not find the key= line in watchdog.sh"
        cls.normaliser = m.group(1)

    def key(self, *problems):
        """Derive an alert key exactly as watchdog.sh does."""
        return subprocess.run(
            ["bash", "-c",
             f'printf "%s\\n" "$@" | {self.normaliser} | md5sum | cut -c1-8',
             "bash", *problems],
            check=True, capture_output=True, text=True).stdout.strip()

    def test_the_regression_two_counts_of_one_problem_share_a_key(self):
        self.assertEqual(self.key(self.M1), self.key(self.M2))

    def test_the_old_behaviour_really_was_broken(self):
        """Documents the defect: the raw text gave two different keys, so the
        6-hour window never applied. Without this the fix above looks like
        tidying rather than a fix."""
        raw = lambda m: subprocess.run(
            ["bash", "-c", 'printf "%s\n" "$1" | md5sum | cut -c1-8', "bash", m],
            check=True, capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(raw(self.M1), raw(self.M2))

    def test_the_same_message_is_still_stable(self):
        self.assertEqual(self.key(self.M1), self.key(self.M1))

    def test_unrelated_problems_keep_separate_keys(self):
        """Over-collapsing would be the opposite failure: a dead cron daemon
        silenced because a throttle alerted an hour earlier."""
        keys = {self.key(m) for m in (
            "cron.service is NOT active",
            "crontab has 3 radar jobs, expected 10 - was it overwritten?",
            "last full sweep was 15h ago (limit 14h at this hour)",
            "fast lane shortlist has collapsed",
            self.M1)}
        self.assertEqual(len(keys), 5, "distinct problems must not collapse")

    def test_a_different_lane_is_a_different_problem(self):
        a = self.key("Radar rate-limited: 9 429s in one daily run")
        b = self.key("Radar rate-limited: 9 429s in one fast run")
        self.assertNotEqual(a, b)

    def test_two_problems_at_once_differ_from_either_alone(self):
        both = self.key("cron.service is NOT active", self.M1)
        self.assertNotIn(both, {self.key(self.M1),
                                self.key("cron.service is NOT active")})

    def test_the_state_file_is_pruned(self):
        """An entry older than REALERT_HOURS can never suppress anything, so
        keeping it only grows the file - one from 2026-11-02 was still there
        on the 18th."""
        self.assertIn("cutoff=$((now - REALERT_HOURS * 3600))", self.src)
        self.assertRegex(self.src, r'awk -v k="\$key" -v c="\$cutoff"')

    def test_the_prune_keeps_live_entries_and_drops_dead_ones(self):
        now = 1_000_000
        cutoff = now - 6 * 3600
        state = ("aaaaaaaa 1\n"                     # ancient
                 f"bbbbbbbb {now - 60}\n"           # fresh, keep
                 f"cccccccc {cutoff - 1}\n"         # just expired
                 f"dddddddd {now - 120}\n")         # fresh, but IS the key
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "state")
            with open(f, "w") as fh:
                fh.write(state)
            out = subprocess.run(
                ["awk", "-v", "k=dddddddd", "-v", f"c={cutoff}",
                 "$1 != k && $2+0 > c", f],
                check=True, capture_output=True, text=True).stdout
        self.assertIn("bbbbbbbb", out)
        self.assertNotIn("aaaaaaaa", out)
        self.assertNotIn("cccccccc", out)
        self.assertNotIn("dddddddd", out)

    def test_the_realert_window_is_still_hours_not_minutes(self):
        m = re.search(r"REALERT_HOURS=(\d+)", self.src)
        self.assertIsNotNone(m)
        self.assertGreaterEqual(int(m.group(1)), 1)



class TestRatecheckRecoveryState(unittest.TestCase):
    """A throttle that has stopped must stop alerting - without going deaf.

    2026-11-18: Workday was paused at 13:30Z and the daily lane dropped to
    zero 429s on the very next run, but the verdict is computed from the DAY's
    worst run (488) and the day's lane total (950), both of which stay true
    until midnight. Every watchdog pass for the rest of the day re-reported a
    throttle that was already over; three pushes reached the phone for one
    incident.

    The cheap fix - "the last run was clean, say nothing" - would have been
    worse than the spam, because a flapping throttle (some runs refused, some
    served) is exactly what this script exists to catch and one clean run
    would silence it half the time. So a hold is earned twice: a streak of
    clean runs AND wall-clock quiet, per lane, with any unrecovered lane
    vetoing the hold for all of them.

    Everything here pins that asymmetry: easy to alert, hard to go quiet.
    """

    @classmethod
    def setUpClass(cls):
        cls.rc = _mod("rc_recov", "ratecheck.py")

    # -- helpers ------------------------------------------------------------

    def seq(self, *counts, step=30):
        """[(utc stamp, 429 count)] oldest first, the last run `step` min ago.

        `step` is the lane's cadence: 30 for the daily sweeps, 5 for the fast
        lane, which is the whole reason the hold needs a clock as well as a
        run count.
        """
        now = datetime.now(timezone.utc)
        n = len(counts)
        return [((now - timedelta(minutes=step * (n - i)))
                 .strftime("%Y-%m-%dT%H:%MZ"), c)
                for i, c in enumerate(counts)]

    def state(self, **lanes):
        return self.rc.recovery_state(lanes, datetime.now(timezone.utc))

    # -- the design ---------------------------------------------------------

    def test_the_whole_design_a_stopped_throttle_recovers(self):
        """488 429s this morning, four clean sweeps since - not an alert."""
        quiet, hot = self.state(daily=self.seq(488, 0, 0, 0, 0))
        self.assertEqual(hot, [])
        self.assertIn("daily", quiet)
        runs, mins = quiet["daily"]
        self.assertEqual(runs, 4)
        self.assertGreaterEqual(mins, self.rc.RECOVERY_MINUTES)

    def test_the_regression_a_flapping_throttle_never_recovers(self):
        """The failure mode the naive fix would have introduced.

        Hundreds of 429s this morning, mostly-clean runs since, but one run
        still being refused. The most recent run is clean, so "last run was
        clean" would have held the alert on a lane that is still losing
        postings. The streak resets on that run, so this does not.
        """
        quiet, hot = self.state(daily=self.seq(350, 0, 0, 0, 7, 0, 0))
        self.assertEqual(quiet, {})
        self.assertEqual(hot, ["daily"])

    def test_a_single_clean_run_is_not_a_recovery(self):
        quiet, hot = self.state(daily=self.seq(488, 0))
        self.assertEqual(hot, ["daily"])

    def test_the_run_streak_must_be_long_enough(self):
        """One short of the threshold holds nothing back."""
        short = [0] * (self.rc.RECOVERY_RUNS - 1)
        quiet, hot = self.state(daily=self.seq(488, *short))
        self.assertEqual(hot, ["daily"], "recovered one run early")
        quiet, hot = self.state(daily=self.seq(488, *short, 0))
        self.assertEqual(hot, [])

    def test_the_clock_matters_as_well_as_the_count(self):
        """The fast lane runs every 5 minutes, so three clean runs is fifteen
        minutes - no evidence at all that a throttle has lifted. The run count
        alone would call that recovered; the RECOVERY_MINUTES floor does not.
        """
        quiet, hot = self.state(fast=self.seq(362, 0, 0, 0, 0, step=5))
        self.assertEqual(hot, ["fast"], "15 minutes of quiet is not recovery")
        enough = [0] * (self.rc.RECOVERY_MINUTES // 5 + 2)
        quiet, hot = self.state(fast=self.seq(362, *enough, step=5))
        self.assertEqual(hot, [])

    def test_a_lane_that_has_not_run_since_is_not_recovered(self):
        """The refresh lane is weekly. If its one run today was throttled,
        there is no later evidence either way, and "no evidence" is not
        recovery - it fails toward alerting."""
        quiet, hot = self.state(refresh=self.seq(9))
        self.assertEqual(quiet, {})
        self.assertEqual(hot, ["refresh"])

    def test_one_hot_lane_vetoes_the_hold_for_every_lane(self):
        """A recovered lane cannot vouch for a lane that is still being
        refused; main() only holds when still_hot is empty."""
        quiet, hot = self.state(daily=self.seq(488, 0, 0, 0, 0),
                                fast=self.seq(0, 0, 40, step=5))
        self.assertIn("daily", quiet)
        self.assertEqual(hot, ["fast"])

    def test_a_lane_that_was_never_throttled_today_abstains(self):
        """It is in neither list: nothing to recover from, and no vote."""
        quiet, hot = self.state(daily=self.seq(488, 0, 0, 0, 0),
                                fast=self.seq(0, 0, 0, step=5))
        self.assertEqual(hot, [])
        self.assertNotIn("fast", quiet)

    def test_an_unreadable_stamp_is_treated_as_live(self):
        """A parse failure must not look like quiet. Same direction as every
        other unknown in here."""
        quiet, hot = self.state(daily=[("not-a-timestamp", 400),
                                       ("also-not", 0), ("nope", 0),
                                       ("still-no", 0)])
        self.assertEqual(quiet, {})
        self.assertEqual(hot, ["daily"])

    def test_the_thresholds_cannot_be_quietly_weakened(self):
        """A floor on the tuning, like the one on PER_SWEEP_ALERT. Dropping
        these to 1 and 0 restores the exact behaviour these tests exist to
        prevent, without touching a line of logic."""
        self.assertGreaterEqual(self.rc.RECOVERY_RUNS, 2)
        self.assertGreaterEqual(self.rc.RECOVERY_MINUTES, 30)

    # -- day_runs: the clean runs are the point -----------------------------

    def test_day_runs_keeps_the_runs_that_had_no_errors(self):
        """scan()'s `errs` holds only runs that HAD a 429, so a clean run
        exists solely as a key in `day_of`. Rebuilding from `errs` alone would
        make every lane look permanently throttled - no clean run could ever
        be counted."""
        day_of = {("daily", "2026-11-18T13:37Z"): "2026-11-18",
                  ("daily", "2026-11-18T14:07Z"): "2026-11-18",
                  ("daily", "2026-11-18T14:37Z"): "2026-11-18"}
        errs = {("daily", "2026-11-18T13:37Z"): 488}
        got = self.rc.day_runs("2026-11-18", errs, day_of)
        self.assertEqual(got["daily"], [("2026-11-18T13:37Z", 488),
                                        ("2026-11-18T14:07Z", 0),
                                        ("2026-11-18T14:37Z", 0)])

    def test_day_runs_ignores_other_days_and_orders_by_time(self):
        day_of = {("daily", "2026-11-18T14:07Z"): "2026-11-18",
                  ("daily", "2026-11-19T00:11Z"): "2026-11-18",
                  ("daily", "2026-11-17T14:07Z"): "2026-11-17"}
        got = self.rc.day_runs("2026-11-18", {}, day_of)
        self.assertEqual([s for s, _ in got["daily"]],
                         ["2026-11-18T14:07Z", "2026-11-19T00:11Z"])
        self.assertNotIn("2026-11-17T14:07Z", str(got))


class TestRatecheckRecoveryEndToEnd(unittest.TestCase):
    """The same thing through main(), where the exit code is what matters.

    morning_check, the watchdog and selftest all read the exit code and
    nothing else, so a recovery that prints nicely and still returns 1 would
    change nothing at all.
    """

    @classmethod
    def setUpClass(cls):
        cls.rc = _mod("rc_e2e", "ratecheck.py")

    def run_lane(self, per_run, step=30, argv=("--days", "2", "--quiet")):
        rc = self.rc
        d = tempfile.mkdtemp()
        now = datetime.now(timezone.utc)
        lines = []
        for i, n in enumerate(per_run):
            ts = (now - timedelta(minutes=step * (len(per_run) - i))
                  ).strftime("%Y-%m-%dT%H:%MZ")
            lines.append("# Job Radar - NEW SINCE LAST RUN - " + ts)
            lines += ["- workday/Accenture: HTTPError HTTP Error 429: "
                      "Too Many Requests"] * n
        with open(os.path.join(d, "radar.log"), "w") as fh:
            fh.write("\n".join(lines) + "\n")
        # An EMPTY targets.json on purpose. These cases are about the
        # alert thresholds, and the live config accepts Workday's refusals
        # outright - pointing at it made nine of these tests pass a
        # suppression off as a threshold result. See
        # TestAcceptanceCannotGoDeaf for the envelope's own tests.
        tgf = os.path.join(d, "targets.json")
        with open(tgf, "w") as fh:
            fh.write("{}")
        keep = (rc.HERE, rc.LANES, jr.TARGETS, sys.argv)
        buf = io.StringIO()
        try:
            rc.HERE, rc.LANES = d, (("daily", "radar.log"),)
            jr.TARGETS = tgf
            sys.argv = ["ratecheck.py"] + list(argv)
            with contextlib.redirect_stdout(buf):
                code = rc.main()
        finally:
            rc.HERE, rc.LANES, jr.TARGETS, sys.argv = keep
        return code, buf.getvalue()

    def test_the_regression_a_finished_incident_is_rc_0(self):
        """488 in one sweep this morning, four clean sweeps since. Before the
        recovery state this was rc=1 until midnight, which is what sent three
        pushes for one incident."""
        code, out = self.run_lane([488, 0, 0, 0, 0])
        self.assertEqual(code, 0)
        self.assertIn("recovered", out)
        self.assertNotIn("!!", out)

    def test_a_live_incident_is_still_rc_1(self):
        code, out = self.run_lane([0, 0, 0, 0, 488])
        self.assertEqual(code, 1)
        self.assertIn("!!", out)

    def test_the_held_total_is_still_reported_and_is_todays(self):
        """The ask was "report the day's total but don't push". The number has
        to be TODAY's, not the window's - `sum(byday.values())` is three days
        of history and reads as one day of catastrophe."""
        code, out = self.run_lane([400, 88, 0, 0, 0])
        self.assertEqual(code, 0)
        self.assertIn("488", out, "the day's total vanished with the alert")

    def test_the_note_survives_quiet_mode(self):
        """--quiet is for the watchdog, which logs this line. If it were
        swallowed the journal would read "no lane is being rate-limited" on a
        day that absorbed 950 refusals."""
        code, out = self.run_lane([488, 0, 0, 0, 0],
                                  argv=("--days", "2", "--quiet"))
        self.assertEqual(code, 0)
        self.assertIn("recovered", out)
        self.assertNotIn("day ", out)        # the table is still suppressed

    def test_recovery_can_only_lower_a_verdict_never_raise_one(self):
        """A day that never crossed a threshold must stay silent, not acquire
        a recovery note explaining an alert that never happened."""
        code, out = self.run_lane([2, 0, 0, 0, 0])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "")

    def test_a_flapping_lane_still_alerts_through_main(self):
        code, out = self.run_lane([350, 0, 0, 0, 7, 0, 0])
        self.assertEqual(code, 1)
        self.assertIn("!!", out)

    def test_the_watchdog_logs_the_recovery_note(self):
        """rc=0 is two different days now, and the watchdog must not print
        "no lane is being rate-limited" on the one that had an incident."""
        with open(os.path.join(HERE, "watchdog.sh")) as fh:
            wd = fh.read()
        # On "\n  1)", not "1)": the latter matches inside the `2>&1)` of the
        # command line itself and slices the arm away to nothing.
        arm = wd.split("ratecheck.py --days 2 --quiet")[1].split("\n  1)")[0]
        self.assertIn('[ -n "$rl" ]', arm)
        self.assertIn("echo", arm)

    def test_selftest_surfaces_the_hold_rather_than_claiming_a_clean_day(self):
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        body = st.split('@check(4, "no lane is being rate-limited")')[1]
        body = body.split("@check(")[0]
        # The grep is generalised to any "-- " explanation line, because
        # rc=0 now covers a recovery AND an accepted condition; asserting the
        # literal "-- recovered:" would have forbidden the second one.
        self.assertIn('startswith("--")', body)
        self.assertIn("rc == 1", body)       # still fails on a live throttle



class TestNoRetryOn4xx(unittest.TestCase):
    """Retrying a 429 cost three refused requests per refused query.

    Until 2026-11-21 fetchcore.req retried every exception, 429 included, 3
    attempts 1s and 2s apart. On that day the daily lane logged 4,081 429s
    against Workday - about 12,000 actual requests into a wall - and the
    retries were measurably futile: three sequential attempts against RBC,
    spaced exactly as req() spaces them, returned `cf-mitigated: challenge`
    all three times, while Alberta Energy Regulator answered 200 all three
    times. The tenant decides, not the attempt.

    A 4xx is the server saying the REQUEST is wrong. 408 and 425 are the two
    in the range that mean "try again", and 5xx and transport errors still
    retry, which is what the retry loop was written for.
    """

    @classmethod
    def setUpClass(cls):
        cls.fc = _mod("fc_retry", "fetchcore.py")

    def err(self, code):
        return urllib.error.HTTPError("http://x", code, "nope", {}, None)

    def test_the_regression_a_429_is_not_retried(self):
        self.assertFalse(self.fc.retryable(self.err(429)))

    def test_no_4xx_is_retried_except_the_two_that_ask_for_it(self):
        for code in (400, 401, 403, 404, 405, 410, 422, 429, 451):
            self.assertFalse(self.fc.retryable(self.err(code)), code)
        for code in self.fc.RETRYABLE_4XX:
            self.assertTrue(self.fc.retryable(self.err(code)), code)

    def test_a_5xx_still_retries(self):
        """The whole point of the retry loop: at 1,370 concurrent tasks a
        single blip would silently drop a whole board."""
        for code in (500, 502, 503, 504):
            self.assertTrue(self.fc.retryable(self.err(code)), code)

    def test_a_transport_failure_still_retries(self):
        for e in (TimeoutError(), OSError("reset"),
                  urllib.error.URLError("dns"), ValueError("truncated")):
            self.assertTrue(self.fc.retryable(e), type(e).__name__)

    def test_a_non_integer_code_does_not_suppress_the_retry(self):
        """An exception carrying a junk .code must not be read as a 4xx.
        Same guard as board_health's classifier."""
        class Weird(Exception):
            code = "429"
        self.assertTrue(self.fc.retryable(Weird()))

    def test_req_makes_one_request_for_a_429_and_three_for_a_500(self):
        """Through req() itself, counting real attempts, because the decision
        is only worth anything where the loop actually runs.

        urllib.request and time are patched on the REAL modules rather than
        through fetchcore's references to them: fetchcore does `import
        urllib.request`, so the module object is shared, and reaching through
        `fc.urllib` would be exactly the cross-module read into a name no
        module declares that selftest's boundary check exists to refuse.
        """
        calls, slept = [], []

        def fake(code):
            def open_(r, timeout=None):
                calls.append(code)
                raise urllib.error.HTTPError("http://x", code, "nope",
                                             _Hdrs({}), None)
            return open_

        keep_open = urllib.request.urlopen
        keep_sleep = time.sleep
        time.sleep = slept.append
        try:
            for code, want in ((429, 1), (500, 3)):
                calls.clear()
                self.fc.forget_backoff()
                urllib.request.urlopen = fake(code)
                with self.assertRaises(urllib.error.HTTPError):
                    self.fc.req("http://x", {"a": 1})
                self.assertEqual(len(calls), want,
                                 f"{code} made {len(calls)} attempts")
        finally:
            urllib.request.urlopen = keep_open
            time.sleep = keep_sleep
        self.assertEqual(slept, [1.0, 2.0], "only the 500 should have slept")


class _Hdrs(dict):
    """Minimal stand-in for an HTTPMessage: .get() and nothing else."""


class TestCloudflareChallengeIsRecorded(unittest.TestCase):
    """Six days of reading a bot challenge as a rate limit.

    Cloudflare serves a managed challenge WITH status 429 and names it in a
    `cf-mitigated` header. Nothing read that header, so every layer called it
    a throttle and ratecheck's remedy line said to lower WD_TENANT_BURST - a
    pacing knob, against a condition that has nothing to do with pacing. A
    single isolated request to RBC on 2026-11-21 came back challenged, which
    is the proof that no burst setting was ever involved.

    req() now re-raises with the header in the message, so the log line
    carries the cause and every reader downstream can tell the two apart.
    """

    @classmethod
    def setUpClass(cls):
        cls.fc = _mod("fc_cf", "fetchcore.py")

    def raise_with(self, headers, code=429):
        def open_(r, timeout=None):
            raise urllib.error.HTTPError("http://x", code,
                                         "Too Many Requests",
                                         _Hdrs(headers), None)
        keep = urllib.request.urlopen
        keep_sleep, time.sleep = time.sleep, lambda *_: None
        urllib.request.urlopen = open_
        self.fc.forget_backoff()
        try:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                self.fc.req("http://x", {"a": 1})
            return cm.exception
        finally:
            urllib.request.urlopen = keep
            time.sleep = keep_sleep

    def test_the_mitigation_reaches_the_message(self):
        e = self.raise_with({"cf-mitigated": "challenge"})
        self.assertIn("cf-mitigated: challenge", str(e))
        self.assertIn("429", str(e))

    def test_the_status_code_survives_the_rewrite(self):
        """board_health.classify reads .code off the exception. Losing it
        while adding the header would trade one blind spot for another."""
        e = self.raise_with({"cf-mitigated": "challenge"})
        self.assertEqual(e.code, 429)
        self.assertIsInstance(e, urllib.error.HTTPError)

    def test_a_plain_429_is_left_alone(self):
        e = self.raise_with({})
        self.assertNotIn("cf-mitigated", str(e))
        self.assertEqual(e.code, 429)

    def test_a_challenge_on_another_status_is_still_recorded(self):
        """Cloudflare also serves challenges as 403. The header is the
        signal, not the status."""
        e = self.raise_with({"cf-mitigated": "challenge"}, code=403)
        self.assertIn("cf-mitigated", str(e))

    def test_it_is_exported(self):
        with open(os.path.join(HERE, "fetchcore.py")) as fh:
            declared = re.search(r"__all__ = \[(.*?)\]", fh.read(), re.S).group(1)
        for name in ('"retryable"', '"RETRYABLE_4XX"', '"CF_MITIGATED"'):
            self.assertIn(name, declared)


class TestChallengeIsNotAThrottle(unittest.TestCase):
    """The two conditions need opposite responses, so they are two buckets.

    A throttle is answered by slowing down. A challenge is not answered at
    all - the only honest moves are to shrink the footprint or stop. Telling
    the reader to slow down is the same class of mistake as telling them to
    prune a board that was merely being throttled, which is the bug this
    classifier was built to fix three days earlier.
    """

    @classmethod
    def setUpClass(cls):
        cls.bh = _mod("bh_cf", "board_health.py")
        cls.rc = _mod("rc_cf", "ratecheck.py")

    def test_a_challenged_429_is_not_filed_as_refused(self):
        self.assertEqual(self.bh.classify("HTTP 429 cf-mitigated", 429),
                         "challenged")

    def test_a_plain_429_is_still_refused(self):
        self.assertEqual(self.bh.classify("HTTP 429", 429), "refused")

    def test_a_challenge_never_says_prune_or_pace(self):
        what, remedy = self.bh.TRIAGE_MSG["challenged"]
        self.assertIn("do NOT prune", remedy)
        self.assertIn("cannot clear", remedy)

    def test_a_404_still_wins_over_a_challenge_marker(self):
        """A dead token that happens to be behind Cloudflare is still a dead
        token, and ordering decides which remedy the reader gets."""
        self.assertEqual(self.bh.classify("HTTP 404 cf-mitigated", 404),
                         "gone")

    def test_every_bucket_has_a_message_and_a_remedy(self):
        for bucket in ("gone", "challenged", "refused", "unclear"):
            what, remedy = self.bh.TRIAGE_MSG[bucket]
            self.assertTrue(what and remedy, bucket)

    def test_the_report_and_the_push_both_know_the_new_bucket(self):
        with open(os.path.join(HERE, "board_health.py")) as fh:
            src = fh.read()
        self.assertIn('for bucket in ("gone", "challenged", "refused", '
                      '"unclear")', src)
        self.assertIn('("challenged", "boards bot-challenged")', src)

    def test_ratecheck_names_the_challenge_when_the_log_shows_one(self):
        """End to end on the real text the sweep logs."""
        line = ("- workday/RBC: HTTPError HTTP Error 429: Too Many Requests "
                "(cf-mitigated: challenge)")
        code, out = _run_ratecheck(self.rc, [line] * 9)
        self.assertEqual(code, 1)
        self.assertIn("BOT-CHALLENGED", out)
        self.assertIn("Pacing cannot clear it", out)
        self.assertNotIn("WD_TENANT_BURST", out)

    def test_the_regression_a_plain_throttle_keeps_the_pacing_advice(self):
        """The old wording is right for a real throttle and must survive."""
        line = "- workday/RBC: HTTPError HTTP Error 429: Too Many Requests"
        code, out = _run_ratecheck(self.rc, [line] * 9)
        self.assertEqual(code, 1)
        self.assertIn("rate-limited", out)
        self.assertIn("WD_TENANT_BURST", out)
        self.assertNotIn("BOT-CHALLENGED", out)

    def test_a_minority_of_challenges_does_not_rename_a_throttle(self):
        """Mixed evidence stays a throttle: the challenge wording tells the
        reader pacing is useless, and that must need a majority to say."""
        chal = ("- workday/RBC: HTTPError HTTP Error 429: Too Many Requests "
                "(cf-mitigated: challenge)")
        plain = "- workday/BMO: HTTPError HTTP Error 429: Too Many Requests"
        code, out = _run_ratecheck(self.rc, [chal] * 2 + [plain] * 8)
        self.assertIn("rate-limited", out)
        self.assertNotIn("BOT-CHALLENGED", out)


def _run_ratecheck(rc, lines):
    """Run ratecheck.main() over a synthetic one-run radar.log."""
    d = tempfile.mkdtemp()
    ts = (datetime.now(timezone.utc) - timedelta(minutes=5)
          ).strftime("%Y-%m-%dT%H:%MZ")
    with open(os.path.join(d, "radar.log"), "w") as fh:
        fh.write(f"# Job Radar - NEW SINCE LAST RUN - {ts}\n")
        fh.write("\n".join(lines) + "\n")
    # Empty config: these cases are about the challenge WORDING, and the live
    # targets.json accepts Workday's refusals, which would suppress the very
    # message under test.
    tgf = os.path.join(d, "targets.json")
    with open(tgf, "w") as fh:
        fh.write("{}")
    keep = (rc.HERE, rc.LANES, jr.TARGETS, sys.argv)
    buf = io.StringIO()
    try:
        rc.HERE, rc.LANES = d, (("daily", "radar.log"),)
        jr.TARGETS = tgf
        sys.argv = ["ratecheck.py", "--days", "2", "--quiet"]
        with contextlib.redirect_stdout(buf):
            code = rc.main()
    finally:
        rc.HERE, rc.LANES, jr.TARGETS, sys.argv = keep
    return code, buf.getvalue()


class TestPlatformCadence(unittest.TestCase):
    """Polling 50 enterprise tenants every 30 minutes, for one job search.

    13 search terms x 50 Workday tenants is 650 queries a run, and the daily
    lane runs 26 times a day: 16,900 queries a day at RBC, TD, BMO, CIBC and
    46 others. Disproportionate however they answer it, and most of it buys
    nothing - an enterprise req lives for weeks, so asking every half hour
    finds the same posting 26 times.

    A pause could not express this: it is all-or-nothing and it expires. A
    cadence says "poll this platform at these hours", which is the actual
    intent, and it is stateless - the clock decides, so two lanes, a manual
    run and a dry run all agree without a lock or a file.

    Every malformed shape fails toward POLLING and says so, exactly like
    _paused. The opposite direction lets one typo cut a platform's coverage
    by 85% while every lane keeps reporting success.
    """

    def at(self, hour, tg=None, minute=10):
        tg = tg if tg is not None else {
            "_cadence": {"workday": {"hours": [7, 11, 15, 19]}}}
        now = datetime(2026, 11, 21, hour, minute).astimezone()
        return jr.paced_sources(tg, now)

    def test_the_whole_design_polled_in_its_hours_skipped_otherwise(self):
        for hour in (7, 11, 15, 19):
            skip, probs = self.at(hour)
            self.assertEqual(skip, {}, f"{hour}:10 should poll")
            self.assertEqual(probs, [])
        for hour in (6, 8, 12, 20, 23, 0):
            skip, _ = self.at(hour)
            self.assertIn("workday", skip, f"{hour}:10 should skip")

    def test_the_skip_reason_names_the_next_slot(self):
        """A suppression has to say when it ends, or it is indistinguishable
        from breakage - the same reason a pause prints its expiry."""
        skip, _ = self.at(8)
        self.assertIn("next 11:00 today", skip["workday"])
        skip, _ = self.at(21)
        self.assertIn("next 07:00 tomorrow", skip["workday"])

    def test_an_hour_boundary_is_inclusive_for_the_whole_hour(self):
        """Hour granularity is the contract: a lane that runs twice in an
        hour polls twice. Pinned so it cannot drift into minute logic
        silently coupled to cron's :07/:37."""
        for minute in (0, 7, 37, 59):
            skip, _ = self.at(11, minute=minute)
            self.assertEqual(skip, {}, f"11:{minute:02d}")

    def test_an_unreadable_cadence_polls_rather_than_skips(self):
        for bad in ({"hours": []}, {"hours": "7,11"}, {}, None, 7, [7, 11],
                    {"hours": [7, 99]}, {"hours": [7, "11"]},
                    {"hours": [7, True]}):
            skip, probs = self.at(9, {"_cadence": {"workday": bad}})
            self.assertEqual(skip, {}, f"{bad!r} suppressed a poll")
            self.assertTrue(probs, f"{bad!r} complained about nothing")

    def test_a_list_instead_of_an_object_paces_nothing(self):
        skip, probs = self.at(9, {"_cadence": ["workday"]})
        self.assertEqual(skip, {})
        self.assertTrue(probs)

    def test_no_cadence_at_all_is_not_a_problem(self):
        self.assertEqual(self.at(9, {}), ({}, []))
        self.assertEqual(self.at(9, {"_cadence": {}}), ({}, []))

    def test_underscore_keys_are_prose_not_platforms(self):
        """targets.json documents itself in _note keys everywhere else, and
        _paused learned this the hard way - its _note was read as a platform
        and complained on every single run."""
        tg = {"_cadence": {"_note": "prose", "_why": "more prose",
                           "workday": {"hours": [7]}}}
        skip, probs = self.at(9, tg)
        self.assertEqual(probs, [])
        self.assertEqual(list(skip), ["workday"])

    def test_one_bad_entry_does_not_hide_a_good_one(self):
        tg = {"_cadence": {"workday": {"hours": [7]}, "lever": {"hours": []}}}
        skip, probs = self.at(9, tg)
        self.assertEqual(list(skip), ["workday"])
        self.assertEqual(len(probs), 1)

    def test_it_is_exported(self):
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            declared = re.search(r"__all__ = \[(.*?)\n\]", fh.read(),
                                 re.S).group(1)
        self.assertIn('"paced_sources"', declared)
        self.assertIn('"PACE_KEY"', declared)


class TestCadenceIsWiredUp(unittest.TestCase):
    """The helper being right is not the lanes honouring it - same as the
    pause. Each test pins one call site."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "targets.json")) as fh:
            cls.tg = json.load(fh)
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            cls.jr_src = fh.read()

    def test_workday_is_on_a_reduced_cadence(self):
        spec = (self.tg.get("_cadence") or {}).get("workday")
        self.assertIsInstance(spec, dict)
        self.assertGreaterEqual(len(spec["hours"]), 2)
        _, probs = jr.paced_sources(self.tg)
        self.assertEqual(probs, [])

    def test_the_boards_are_still_in_targets(self):
        """A cadence must not be implemented by deleting the board list - the
        50 tenants, their clusters and their sites are not re-derivable."""
        self.assertGreaterEqual(len(self.tg["workday"]), 50)

    def test_the_sweep_skips_a_paced_platform(self):
        self.assertIn("paced, pace_problems = paced_sources(tg)", self.jr_src)
        # Behaviour is tested in TestRetryOfBoardsNotReadInFull; this pins
        # that the skip is still counted for the footer.
        self.assertRegex(self.jr_src,
                         r"pace_skipped\[src\] = len\(toks\) - len\(again\)")

    def test_a_pause_outranks_a_cadence(self):
        """Both suppress, and a platform that is both must be reported as
        paused - the stronger and time-boxed statement - not as paced."""
        self.assertLess(self.jr_src.index("if src in paused:"),
                        self.jr_src.index("if src in paced:"))

    def test_the_sweep_footer_announces_it(self):
        """An unannounced suppression is indistinguishable from a bug."""
        self.assertIn("Platforms on a reduced cadence", self.jr_src)
        self.assertIn("`_cadence` is malformed", self.jr_src)

    def test_morning_check_reports_it_even_in_a_polling_hour(self):
        """"Not polled right now" and "not polled at all today" look the same
        from outside, and only one of them is fine."""
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            mc = fh.read()
        self.assertIn("paced, pace_problems = jr.paced_sources(tg)", mc)
        self.assertIn("REDUCED CADENCE", mc)

    def test_selftest_bounds_it(self):
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        self.assertIn('@check(3, "any platform cadence is well-formed and '
                      'leaves coverage")', st)
        self.assertIn("MIN_SLOTS", st)

    def test_board_health_deliberately_does_NOT_honour_the_cadence(self):
        """A deliberate asymmetry, so it gets a test rather than a comment.

        board_health samples each board ONCE a day - 50 requests for all of
        Workday - and it is the thing that notices a board has stopped
        answering. If it honoured the cadence it would skip Workday whenever
        the 06:50 run fell outside a slot, the error counters would never
        move, and the radar would lose the one lane that can tell a dead
        token from a refusal. It honours the PAUSE, which is bounded and
        total; a cadence is neither.
        """
        with open(os.path.join(HERE, "board_health.py")) as fh:
            bh = fh.read()
        self.assertIn("jr.paused_sources(tg)", bh)
        self.assertNotIn("paced_sources", bh)



class TestAcceptedRefusals(unittest.TestCase):
    """The only suppression in the radar whose failure mode is silence.

    A pause stops polling and a cadence polls less; both cost coverage you
    can see in a footer. An acceptance changes neither - the boards are still
    polled, still refusing - and only agrees not to say so. A wrong one is
    invisible by construction, which is why every shape below has to fail
    toward ALERTING.

    It exists because the Workday refusals are understood, permanent and not
    ours to fix: Cloudflare serves a bot challenge on 41 of 50 tenants and
    nothing on this side clears it. Being paged every six hours for a week
    about a decision already taken is how people learn to ignore a channel.
    """

    def spec(self, **over):
        s = {"until": "2099-01-01T00:00:00Z", "why": "x" * 70,
             "ceiling_per_run": 500, "ceiling_per_day": 5000}
        s.update(over)
        return s

    def acc(self, spec, platform="workday"):
        return jr.accepted_refusals({"_accepted": {platform: spec}})

    def test_a_well_formed_acceptance_is_in_force(self):
        live, probs = self.acc(self.spec())
        self.assertEqual(probs, [])
        self.assertEqual(list(live), ["workday"])

    def test_the_whole_design_an_expiry_un_suppresses_by_itself(self):
        """Not a complaint - an expiry doing its job is the design working,
        and the alert it lets through is the report. This is what makes the
        decision reviewable without anyone remembering to review it."""
        live, probs = self.acc(self.spec(until="2020-01-01T00:00:00Z"))
        self.assertEqual(live, {})
        self.assertEqual(probs, [])

    def test_the_expiry_boundary_is_not_off_by_one(self):
        past = (datetime.now(timezone.utc) - timedelta(seconds=30))
        soon = (datetime.now(timezone.utc) + timedelta(minutes=5))
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        self.assertEqual(self.acc(self.spec(until=past.strftime(fmt)))[0], {})
        self.assertIn("workday",
                      self.acc(self.spec(until=soon.strftime(fmt)))[0])

    def test_a_missing_field_accepts_nothing(self):
        for drop in ("until", "why", "ceiling_per_run", "ceiling_per_day"):
            s = self.spec()
            del s[drop]
            live, probs = self.acc(s)
            self.assertEqual(live, {}, f"accepted without {drop}")
            self.assertIn(drop, probs[0])

    def test_a_ceiling_must_be_a_positive_integer(self):
        """A ceiling of 0 or None would accept a condition at any size, which
        is the difference between "we expect ~400 refusals" and "we have
        stopped looking"."""
        for bad in (0, -1, None, "500", 1.5, True):
            for key in ("ceiling_per_run", "ceiling_per_day"):
                live, probs = self.acc(self.spec(**{key: bad}))
                self.assertEqual(live, {}, f"{key}={bad!r} was accepted")
                self.assertTrue(probs)

    def test_a_naive_or_unreadable_expiry_accepts_nothing(self):
        for bad in ("2099-01-01T00:00:00", "soon", "", 2099, None):
            live, probs = self.acc(self.spec(until=bad))
            self.assertEqual(live, {}, f"until={bad!r} was accepted")
            self.assertTrue(probs)

    def test_a_non_object_spec_accepts_nothing(self):
        for bad in ("yes", 1, ["workday"], None):
            live, probs = self.acc(bad)
            self.assertEqual(live, {})
            self.assertTrue(probs)

    def test_a_list_instead_of_an_object_accepts_nothing(self):
        live, probs = jr.accepted_refusals({"_accepted": ["workday"]})
        self.assertEqual(live, {})
        self.assertTrue(probs)

    def test_no_acceptance_at_all_is_not_a_problem(self):
        self.assertEqual(jr.accepted_refusals({}), ({}, []))
        self.assertEqual(jr.accepted_refusals({"_accepted": {}}), ({}, []))

    def test_underscore_keys_are_prose_not_platforms(self):
        live, probs = jr.accepted_refusals(
            {"_accepted": {"_note": "prose", "workday": self.spec()}})
        self.assertEqual(probs, [])
        self.assertEqual(list(live), ["workday"])

    def test_one_bad_entry_does_not_accept_or_hide_the_other(self):
        live, probs = jr.accepted_refusals(
            {"_accepted": {"workday": self.spec(), "lever": {"why": "x"}}})
        self.assertEqual(list(live), ["workday"])
        self.assertEqual(len(probs), 1)

    def test_it_is_exported(self):
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            declared = re.search(r"__all__ = \[(.*?)\n\]", fh.read(),
                                 re.S).group(1)
        self.assertIn('"accepted_refusals"', declared)
        self.assertIn('"ACCEPT_KEY"', declared)


class TestAcceptanceCannotGoDeaf(unittest.TestCase):
    """Through ratecheck, where the suppression actually happens.

    Each test is one way the envelope could have hidden something real. The
    rule it enforces: acceptance applies only when EVERY refusal today
    belongs to an accepted platform AND sits inside that platform's measured
    ceilings. Anything else alerts.
    """

    WD = ("- workday/RBC: HTTPError HTTP Error 429: Too Many Requests "
          "(cf-mitigated: challenge)")
    GH = "- greenhouse/stripe: HTTPError HTTP Error 429: Too Many Requests"
    NOBOARD = "HTTPError HTTP Error 429: Too Many Requests"

    @classmethod
    def setUpClass(cls):
        cls.rc = _mod("rc_accept", "ratecheck.py")

    def spec(self, **over):
        s = {"until": "2099-01-01T00:00:00Z", "why": "x" * 70,
             "ceiling_per_run": 500, "ceiling_per_day": 5000}
        s.update(over)
        return s

    def go(self, lines, accepted=None, runs=1):
        """Run main() over a synthetic log with a synthetic targets.json.

        NOT named `run`: that is unittest.TestCase.run, and shadowing it
        makes every test in the class fail with "'TextTestResult' object is
        not iterable" from inside the runner.
        """
        rc = self.rc
        d = tempfile.mkdtemp()
        now = datetime.now(timezone.utc)
        out = []
        for i in range(runs):
            ts = (now - timedelta(minutes=40 * (runs - i))
                  ).strftime("%Y-%m-%dT%H:%MZ")
            out.append(f"# Job Radar - NEW SINCE LAST RUN - {ts}")
            out += lines
        with open(os.path.join(d, "radar.log"), "w") as fh:
            fh.write("\n".join(out) + "\n")
        tgf = os.path.join(d, "targets.json")
        with open(tgf, "w") as fh:
            json.dump({"_accepted": accepted} if accepted else {}, fh)
        keep = (rc.HERE, rc.LANES, jr.TARGETS, sys.argv)
        buf = io.StringIO()
        try:
            rc.HERE, rc.LANES = d, (("daily", "radar.log"),)
            jr.TARGETS = tgf
            sys.argv = ["ratecheck.py", "--days", "2", "--quiet"]
            with contextlib.redirect_stdout(buf):
                code = rc.main()
        finally:
            rc.HERE, rc.LANES, jr.TARGETS, sys.argv = keep
        return code, buf.getvalue()

    def test_the_whole_design_an_accepted_platform_does_not_alert(self):
        code, out = self.go([self.WD] * 9, {"workday": self.spec()})
        self.assertEqual(code, 0)
        self.assertIn("accepted", out)
        self.assertNotIn("!!", out)

    def test_the_total_is_still_reported(self):
        """Accepted is not hidden. The number has to stay on the page or the
        next reader cannot tell a steady condition from a growing one."""
        code, out = self.go([self.WD] * 9, {"workday": self.spec()})
        self.assertIn("9 refusals", out)
        self.assertIn("2099-01-01", out, "the expiry must be visible")

    def test_an_unaccepted_platform_breaks_the_whole_acceptance(self):
        """ONE greenhouse refusal among nine accepted ones must alert. This
        is the test that stops the envelope becoming a blanket."""
        code, out = self.go([self.WD] * 9 + [self.GH],
                             {"workday": self.spec()})
        self.assertEqual(code, 1)
        self.assertIn("!!", out)
        self.assertIn("greenhouse is not accepted", out)

    def test_exceeding_the_per_run_ceiling_alerts(self):
        code, out = self.go([self.WD] * 12,
                             {"workday": self.spec(ceiling_per_run=11)})
        self.assertEqual(code, 1)
        self.assertIn("over its ceiling", out)

    def test_exceeding_the_daily_ceiling_alerts(self):
        """Each run inside the per-run ceiling, the day over its own - the
        slow-bleed shape, which a per-run ceiling alone cannot see."""
        code, out = self.go([self.WD] * 6, runs=3,
                             accepted={"workday": self.spec(
                                 ceiling_per_run=10, ceiling_per_day=15)})
        self.assertEqual(code, 1)
        self.assertIn("daily ceiling", out)

    def test_an_expired_acceptance_alerts(self):
        code, out = self.go([self.WD] * 9,
                             {"workday": self.spec(
                                 until="2020-01-01T00:00:00Z")})
        self.assertEqual(code, 1)
        self.assertIn("!!", out)

    def test_a_malformed_acceptance_alerts_and_says_so(self):
        code, out = self.go([self.WD] * 9,
                             {"workday": self.spec(ceiling_per_run=0)})
        self.assertEqual(code, 1)
        self.assertIn("_accepted is malformed", out)

    def test_a_refusal_with_no_readable_board_blocks_acceptance(self):
        """"Refusals I cannot attribute" must never be filed under "refusals
        we agreed to ignore". If the log shape ever changes so boards stop
        parsing, this fails loudly instead of accepting everything."""
        code, out = self.go([self.WD] * 9 + [self.NOBOARD] * 3,
                             {"workday": self.spec()})
        self.assertEqual(code, 1)
        self.assertIn("could not be attributed", out)

    def test_no_acceptance_configured_still_alerts(self):
        code, out = self.go([self.WD] * 9)
        self.assertEqual(code, 1)

    def test_acceptance_cannot_create_an_alert(self):
        """A quiet day must stay quiet and must not grow an acceptance note
        explaining a suppression of nothing."""
        code, out = self.go([self.WD], {"workday": self.spec()})
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "")

    def test_selftest_bounds_the_acceptance(self):
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        self.assertIn('@check(3, "any accepted refusals are bounded and '
                      'justified")', st)
        for guard in ("MAX_ACCEPT_DAYS", "MIN_WHY"):
            self.assertIn(guard, st)

    def test_morning_check_prints_it_every_day(self):
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            mc = fh.read()
        self.assertIn("jr.accepted_refusals(tg)", mc)
        self.assertIn("REFUSALS ACCEPTED until", mc)

    def test_the_live_config_accepts_workday_and_is_bounded(self):
        """The decision taken on 2026-11-21: live with the reduced coverage.
        Pinned so that lifting it is a deliberate edit, and bounded so it
        lifts itself if nobody edits anything.

        It asserts the ENTRY, not that the entry is in force today. An expiry
        that has lapsed is the design working - accepted_refusals says so in
        as many words - and a test that reds out on the calendar advancing is
        a trap: the pre-commit hook runs this file, so from the moment the
        envelope lifted on 2026-11-28 at 07:00 every commit was blocked and
        every morning check read FAILED while nothing at all was wrong. A
        suite that goes red on schedule teaches the reader to ignore red,
        which is the same disease as a monitor going deaf.
        """
        with open(os.path.join(HERE, "targets.json")) as fh:
            tg = json.load(fh)
        _, probs = jr.accepted_refusals(tg)
        self.assertEqual(probs, [])
        raw = {k: v for k, v in (tg.get(jr.ACCEPT_KEY) or {}).items()
               if not k.startswith("_")}
        self.assertIn("workday", raw,
                      "the entry is the record of the 2026-11-21 decision and "
                      "of its ceilings; removing it should be deliberate, and "
                      "letting it expire does not remove it")
        entry = raw["workday"]
        when = datetime.fromisoformat(entry["until"].replace("Z", "+00:00"))
        days = (when - datetime.now(timezone.utc)).total_seconds() / 86400.0
        self.assertLess(days, 30, "an acceptance this long is not a review")
        self.assertIn("cf-mitigated", entry["why"])


class TestCeilingsClearTheirOwnWorstCase(unittest.TestCase):
    """An accepted condition has to be accepted at its ARITHMETIC size.

    The acceptance envelope went live on 2026-11-21 with ceilings taken from
    the worst day then on record: 500 per run against a measured 467, 5,000
    per day against a measured ~4,400. Both were under the real worst case,
    because an observed day is the LUCKY case - the Cloudflare challenge is
    per request, so some queries get through and the refusal count lands
    below the fan-out rather than at it.

    The replacement was then wrong in the other direction. On 2026-11-24 the
    ceilings were raised to 700 and 5,600, sized as 50 tenants x 14 REQUESTS
    - but no counter here has ever counted requests. cronwrap.sh and
    ratecheck.py both regex `HTTP Error 429` out of a lane log, and the sweep
    appends exactly one error line per task, so the unit is LINES. The same
    day's read change collapsed 13 tasks per tenant to one, which took the
    counter's own maximum down to 50 per run while the ceiling stood at 700.
    An unreachable ceiling is the worse bug of the two: a low one fires when
    it should not, a high one can never fire at all, so the config reads as
    bounded while the alert is dead - the silence the entry exists to prevent.

    So the property is a WINDOW, not a floor: at least the worst case, under
    twice it. Both ends come from the live board list and the live `expand`,
    and these tests assert it on the live config rather than on the wording
    in selftest.py, so they fail on numbers that have actually shipped.
    """

    RUNS_PER_HOUR = 2       # the daily lane fires at :07 and :37

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "targets.json")) as fh:
            cls.tg = json.load(fh)

    def entries(self):
        """Every acceptance PRESENT, in force or lapsed.

        Checking only the in-force ones meant that the moment the envelope
        expired (2026-11-28 07:00) the suite went red AND stopped checking
        the numbers - the two worst possible reactions to a planned event,
        arriving together. A lapsed entry still has to carry right ceilings:
        renewing one is a one-word edit to `until`, and nothing else would
        re-read what it carries.
        """
        return {k: v for k, v in (self.tg.get(jr.ACCEPT_KEY) or {}).items()
                if not k.startswith("_") and isinstance(v, dict)
                and "ceiling_per_run" in v and "ceiling_per_day" in v}

    def worst_run(self, src):
        """Refusal lines in one fully dark run: one per task, and `expand` is
        what turns a board entry into tasks. Asking the real expand means a
        change to the fan-out moves this with it - the 2026-11-24 collapse
        from 650 tasks to 50 would otherwise have gone unnoticed here too."""
        return sum(len(adapters.expand(src, tok))
                   for tok in (self.tg.get(src) or []))

    def test_a_fully_refused_run_is_inside_the_per_run_ceiling(self):
        entries = self.entries()
        self.assertTrue(entries, "no acceptance entry at all, so there is "
                                 "nothing here to bound")
        for src, spec in entries.items():
            worst = self.worst_run(src)
            self.assertGreaterEqual(
                spec["ceiling_per_run"], worst,
                f"{src}: every task refused is {worst} lines in one run, over "
                f"the {spec['ceiling_per_run']} ceiling - the known condition "
                f"would fire the alert it is meant to suppress")

    def test_a_fully_refused_day_is_inside_the_per_day_ceiling(self):
        paced = self.tg.get(jr.PACE_KEY) or {}
        for src, spec in self.entries().items():
            hours = (paced.get(src) or {}).get("hours")
            if not isinstance(hours, list) or not hours:
                continue
            polls = jr.polls_per_day(paced.get(src), self.RUNS_PER_HOUR)
            worst = self.worst_run(src) * polls
            self.assertGreaterEqual(
                spec["ceiling_per_day"], worst,
                f"{src}: {len(hours)} cadence hours is {polls} polls, not "
                f"{len(hours)} - a fully refused day is {worst}, over the "
                f"{spec['ceiling_per_day']} ceiling")

    def test_the_ceilings_are_not_so_loose_they_stop_meaning_anything(self):
        """A ceiling has to be a tripwire, not a formality. Above the worst
        case it must still be close enough to it that one more tenant, or one
        more search term, is what trips it - not a tenfold change."""
        for src, spec in self.entries().items():
            worst = self.worst_run(src)
            if not worst:
                continue
            self.assertLess(
                spec["ceiling_per_run"], worst * 2,
                f"{src}: a per-run ceiling at more than twice the worst case "
                f"cannot detect an escalation")

    def test_selftest_checks_this_on_every_run_not_just_here(self):
        """The property belongs on the live config at every invocation. This
        test only proves the numbers are right TODAY; selftest is what keeps
        them right when a tenant or a search term is added."""
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        self.assertIn("ceiling_per_run", st)
        self.assertIn("RUNS_PER_HOUR", st)
        self.assertIn("adapters.expand", st)
        self.assertIn("is under the", st)

    def test_selftest_rejects_a_ceiling_nothing_can_ever_breach(self):
        """The upper end of the window has to be checked where it runs every
        morning, not only here. 700 against a reachable maximum of 50 passed
        every test in this file for a day because the only assertion on the
        upper bound lived in test_pure, which the cron lanes never run."""
        with open(os.path.join(HERE, "selftest.py")) as fh:
            st = fh.read()
        self.assertIn("over twice the", st)
        self.assertIn("can ever breach", st)

    def test_one_error_line_per_task_is_what_makes_the_unit_lines(self):
        """Everything above rests on this: the sweep records exactly ONE
        error per task, so a dark run cannot produce more lines than it has
        tasks however many requests each task made behind it. A second
        append, or one moved inside a retry or page loop, would put the
        ceilings back in request units without changing a single number."""
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            body = fh.read()
        self.assertEqual(
            body.count("errors.append("), 1,
            "more than one place appends a board error: the ceilings are in "
            "lines per task and that is no longer one line per task")

    def test_the_counters_count_lines_not_requests(self):
        """Named so the next reader cannot repeat 2026-11-24: both counters
        read the digest TEXT. Nothing anywhere counts actual requests, so a
        ceiling in request units is comparing against a number that is never
        produced."""
        with open(os.path.join(HERE, "cronwrap.sh")) as fh:
            wrap = fh.read()
        self.assertIn("re.findall", wrap)
        self.assertIn("429", wrap)
        with open(os.path.join(HERE, "ratecheck.py")) as fh:
            rc = fh.read()
        self.assertIn("HTTP_429", rc)
        self.assertIn("re.compile", rc)

    def test_the_two_runs_an_hour_fact_is_written_down(self):
        """Reading four cadence hours as four polls is half of how the first
        ceilings came out low. The :07/:37 schedule is the reason, and it
        lives in cron, so the places that do the arithmetic say so."""
        for name in ("selftest.py", "targets.json"):
            with open(os.path.join(HERE, name)) as fh:
                body = fh.read()
            self.assertIn(":37", body, f"{name} does the arithmetic without "
                                       f"recording why a cadence hour is two "
                                       f"polls")


class TestWorkdayReadsTheWholeBoard(unittest.TestCase):
    """One empty query per tenant, with the two fallbacks that make it safe.

    Measured 2026-11-24 on the four tenants Cloudflare does not challenge, an
    empty searchText is a strict SUPERSET of all 13 keyword terms: UBC 123
    jobs against 29, Desjardins 296 against 107, HOOPP 27 against 13, AIMCo 7
    against 7, and in every case zero jobs that a keyword found and the empty
    query missed. The keyword read was never the filter we wanted - it was a
    workaround for paging cost that silently dropped every req whose text
    missed all 13 terms.

    Two things make it unsafe on their own, and both fall back to keywords:

      * NO COUNTRY FACET. 35 of the 50 tenants have no country_facet in the
        config, so it is detected live - and _wd_country_facet caches a
        failure as None. Without the facet an empty query is the tenant's
        ENTIRE GLOBAL board, which is how PwC reaches 3,859 reqs, and paging
        has no other bound. A keyword is itself the bound.
      * THE FULL READ WAS REFUSED. The Cloudflare challenge is per request,
        so 13 terms are 13 independent chances where one is one. On
        2026-11-24 RBC, TD, BMO and CIBC each got 1-4 of 13 through while
        every single-request attempt was refused outright. Dropping to one
        query would have turned a trickle into nothing.
    """

    @classmethod
    def setUpClass(cls):
        cls.W = adapters.platform("workday")

    def setUp(self):
        self.W.WD_READS.clear()
        self.W.WD_TRUNCATED.clear()
        self.W._WD_FACET_CACHE.clear()
        self._req = self.W.req
        self.calls = []

    def tearDown(self):
        self.W.req = self._req
        self.W.WD_READS.clear()
        self.W._WD_FACET_CACHE.clear()

    def fake(self, handler):
        """Patch the adapter's own `req`. Not fetchcore's: the boundary check
        forbids this file reaching through a watched module, and patching the
        shared one would also silence every other adapter's tests."""
        def r(url, data=None, **kw):
            self.calls.append(dict(data or {}))
            return handler(url, dict(data or {}))
        self.W.req = r

    TOK = {"name": "T", "tenant": "t", "cluster": "wd3", "site": "s",
           "country_facet": "Country"}

    @staticmethod
    def page(n, total, start=0):
        return {"total": total,
                "jobPostings": [{"title": f"job{start+i}",
                                 "externalPath": f"/job/Toronto/j{start+i}",
                                 "postedOn": "Posted Today",
                                 "locationsText": "Toronto, ON"}
                                for i in range(n)]}

    # ---- the happy path ----------------------------------------------

    def test_a_facet_and_a_clean_board_means_one_empty_query(self):
        self.fake(lambda u, d: self.page(3, 3))
        rows = self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(len(rows), 3)
        self.assertEqual([c["searchText"] for c in self.calls], [""])
        self.assertEqual([(n, h) for n, h, _ in self.W.WD_READS], [("T", "full")])

    def test_the_full_read_pages_to_total(self):
        def h(u, d):
            off = d["offset"]
            return self.page(20 if off < 40 else 5, 45, off)
        self.fake(h)
        rows = self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(len(rows), 45)
        self.assertEqual([c["offset"] for c in self.calls], [0, 20, 40])
        self.assertEqual({c["searchText"] for c in self.calls}, {""})

    def test_the_full_read_applies_the_canada_facet(self):
        self.fake(lambda u, d: self.page(1, 1))
        self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(self.calls[0]["appliedFacets"],
                         {"Country": [self.W.WD_CANADA]})

    # ---- fallback 1: the board is too big to page --------------------

    def test_a_small_board_with_no_facet_still_gets_the_full_read(self):
        """Gating on the facet was the FIRST version of this and it was
        wrong. 35 of the 50 tenants have no country_facet in the config, and
        UBC is one of them - its whole 123-row board is already Canadian, so
        gating sent it back to a 29-row keyword read for no reason. The facet
        is an optimiser, not a gate."""
        self.fake(lambda u, d: self.page(3, 3))
        tok = {k: v for k, v in self.TOK.items() if k != "country_facet"}
        rows = self.W.fetch_workday(tok)
        self.assertEqual(len(rows), 3)
        self.assertEqual(self.W.WD_READS[0][1], "full")
        self.assertIn("no facet", self.W.WD_READS[0][2])

    def test_a_board_bigger_than_the_cap_falls_back_to_keywords(self):
        """The case the facet gate was reaching for, bounded properly: PwC
        has no country facet, so an empty query is 3,859 global reqs. The
        tenant reports that on page one, so it costs ONE request to rule
        out."""
        big = self.W.WD_FULL_MAX_ROWS + 1
        self.fake(lambda u, d: self.page(20, big, d["offset"]))
        rows = self.W.fetch_workday(dict(self.TOK))
        paged_empty = [c for c in self.calls
                       if c["searchText"] == "" and c["limit"] == self.W.WD_PAGE]
        self.assertEqual(len(paged_empty), 1,
                         "a too-big board must cost exactly one request")
        self.assertEqual(self.W.WD_READS[0][1], "keywords")
        self.assertIn("too big", self.W.WD_READS[0][2])
        self.assertTrue(rows, "the keyword fallback still has to return rows")

    def test_a_board_exactly_at_the_cap_is_read_in_full(self):
        """The boundary belongs on the readable side: WD_FULL_MAX_ROWS is
        what we are willing to page, not one less."""
        cap = self.W.WD_FULL_MAX_ROWS
        def h(u, d):
            off = d["offset"]
            return self.page(min(20, cap - off), cap, off)
        self.fake(h)
        rows = self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(len(rows), cap)
        self.assertEqual(self.W.WD_READS[0][1], "full")

    def test_an_explicit_max_pages_scales_the_cap_rather_than_lifting_it(self):
        """Exempting a pinned budget from the cap was the SECOND wrong version
        of this. PwC pins max_pages=2 and has no country facet, so an exempt
        full read is the top 40 rows of a 3,859-req GLOBAL board ranked by
        relevance - where 13 keyword rankings over the same 2 pages are what
        actually surface the Canadian infra roles. The budget scales the cap,
        so a board that does not fit its own budget goes to keywords."""
        self.fake(lambda u, d: self.page(20, 99999, d["offset"]))
        rows = self.W.fetch_workday({**self.TOK, "max_pages": 2})
        self.assertEqual(self.W.WD_READS[0][1], "keywords")
        self.assertIn("too big", self.W.WD_READS[0][2])
        paged_empty = [c for c in self.calls
                       if c["searchText"] == "" and c["limit"] == self.W.WD_PAGE]
        self.assertEqual(len(paged_empty), 1)
        self.assertTrue(rows)

    def test_a_pinned_budget_that_does_fit_reads_in_full(self):
        """The budget is a cap, not a veto: a board inside it is read whole."""
        self.fake(lambda u, d: self.page(20, 40, d["offset"]))
        rows = self.W.fetch_workday({**self.TOK, "max_pages": 2})
        self.assertEqual(len(rows), 40)
        self.assertEqual(self.W.WD_READS[0][1], "full")

    def test_the_two_live_pinned_targets_both_go_to_keywords(self):
        """CIBC (~505 reqs, pinned 15 pages = 300) and PwC (3,859 global,
        pinned 2 pages = 40) are the only pinned targets in the live config,
        and both exceed their own budget - so both keep the keyword read they
        were already getting. Pinned here so a config edit that silently
        changes how they are read has to be deliberate."""
        with open(os.path.join(HERE, "targets.json")) as fh:
            tg = json.load(fh)
        pinned = {t["name"]: t["max_pages"] for t in tg["workday"]
                  if t.get("max_pages")}
        self.assertEqual(pinned, {"CIBC": 15, "PwC Canada": 2})

    # ---- fallback 2: the full read was refused ------------------------

    def _refuse_empty(self, code):
        def h(u, d):
            if d["searchText"] == "":
                raise _Err(code)
            return self.page(1, 1)
        return h

    def test_a_429_on_the_full_read_falls_back_to_keywords(self):
        self.fake(self._refuse_empty(429))
        rows = self.W.fetch_workday(dict(self.TOK))
        sent = [c["searchText"] for c in self.calls]
        self.assertEqual(sent[0], "")
        self.assertEqual(sorted(set(sent[1:])), sorted(self.W.WD_QUERIES))
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.W.WD_READS[0][1], "keywords")
        self.assertIn("429", self.W.WD_READS[0][2])

    def test_a_403_on_the_full_read_also_falls_back(self):
        self.fake(self._refuse_empty(403))
        self.assertEqual(len(self.W.fetch_workday(dict(self.TOK))), 1)

    def test_any_other_error_is_raised_not_papered_over(self):
        """A 404 is a dead token and board_health has to see it. Retrying it
        as 13 keyword queries would turn one honest error into 13 and report
        the board as merely empty."""
        self.fake(self._refuse_empty(404))
        with self.assertRaises(Exception) as cm:
            self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(getattr(cm.exception, "code", None), 404)
        self.assertEqual([c["searchText"] for c in self.calls], [""])

    def test_every_term_refused_raises_rather_than_reporting_empty(self):
        """A refused board and an empty board need opposite remedies, and
        '0 jobs' is the signature of a dead token - board_health alerts on
        it. So a total refusal must surface as an error."""
        def h(u, d):
            raise _Err(429)
        self.fake(h)
        with self.assertRaises(Exception) as cm:
            self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(getattr(cm.exception, "code", None), 429)

    def test_a_partial_keyword_refusal_keeps_what_got_through(self):
        """The lottery this fallback exists for: on 2026-11-24 RBC got 2 of
        13 terms through. Those 2 are the whole point."""
        lucky = self.W.WD_QUERIES[3]
        def h(u, d):
            q = d["searchText"]
            if q == "" or q != lucky:
                raise _Err(429)
            return self.page(2, 2)
        self.fake(h)
        rows = self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(len(rows), 2)

    # ---- the caller that names a term --------------------------------

    def test_an_explicit_term_is_honoured_as_one_query(self):
        """board_health probes with a single query and must not trigger a
        13-term fallback - it samples 579 boards and would multiply its own
        footprint by 13 on every challenged one."""
        self.fake(lambda u, d: self.page(1, 1))
        rows = self.W.fetch_workday({**self.TOK, "_query": "devops"})
        self.assertEqual([c["searchText"] for c in self.calls], ["devops"])
        self.assertEqual(len(rows), 1)

    def test_board_healths_empty_probe_still_reads_the_full_board(self):
        """board_health passes _query='' deliberately. Empty is not a term,
        so it gets the full read - which is what it was already doing, and
        why its counts are the evidence this change rests on."""
        self.fake(lambda u, d: self.page(2, 2))
        rows = self.W.fetch_workday({**self.TOK, "_query": ""})
        self.assertEqual([c["searchText"] for c in self.calls], [""])
        self.assertEqual(len(rows), 2)

    # ---- the page budget ---------------------------------------------

    def test_the_full_read_gets_the_deeper_page_budget(self):
        """Paging is the ONLY bound on an empty query, so the keyword budget
        of 15 pages would truncate the big banks - board_health read exactly
        300 for RBC, BMO, TD, CIBC, uOttawa and Ledcor, which is 15 x 20."""
        self.assertGreater(self.W.WD_FULL_MAX_PAGES, self.W.WD_MAX_PAGES)
        # `total` sits exactly at the cap, so the row guard allows it and the
        # PAGE budget is what stops the read.
        self.fake(lambda u, d: self.page(20, self.W.WD_FULL_MAX_ROWS, d["offset"]))
        rows = self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(len(self.calls), self.W.WD_FULL_MAX_PAGES)
        self.assertEqual(len(rows), self.W.WD_FULL_MAX_PAGES * self.W.WD_PAGE)

    def test_the_full_read_can_never_truncate_silently(self):
        """An invariant worth stating: the row cap IS the page budget
        (WD_FULL_MAX_ROWS == WD_FULL_MAX_PAGES x WD_PAGE), so a full read
        either reads the whole board or declines it and uses keywords. There
        is no third outcome where it quietly returns a prefix - which is the
        failure the old blind `while offset < 40` ceiling used to produce,
        and the reason WD_TRUNCATED exists at all."""
        self.assertEqual(self.W.WD_FULL_MAX_ROWS,
                         self.W.WD_FULL_MAX_PAGES * self.W.WD_PAGE)
        self.fake(lambda u, d: self.page(20, self.W.WD_FULL_MAX_ROWS, d["offset"]))
        rows = self.W.fetch_workday(dict(self.TOK))
        self.assertEqual(len(rows), self.W.WD_FULL_MAX_ROWS)
        self.assertEqual(self.W.WD_TRUNCATED, [],
                         "a complete read must not report truncation")

    def test_the_keyword_path_still_reports_truncation(self):
        """WD_TRUNCATED is the register that caught CIBC, whose 'linux' query
        matches 489 of 490 reqs. The keyword path has no row cap, so it is
        still where silent truncation could happen and still has to say so."""
        self.fake(lambda u, d: self.page(20, 99999, d["offset"]))
        tok = {k: v for k, v in self.TOK.items() if k != "country_facet"}
        self.W.fetch_workday(tok)          # too big -> keyword fallback
        self.assertTrue(self.W.WD_TRUNCATED)
        self.assertIn("workday/T", self.W.WD_TRUNCATED[0])

    def test_a_pinned_budget_never_reports_truncation(self):
        """A deliberate shallow read is not accidental truncation -
        WD_TRUNCATED is the register that caught CIBC, and warning about PwC
        every half hour would train the reader to ignore it. Checked on the
        keyword path, which is where a pinned target actually ends up."""
        self.fake(lambda u, d: self.page(20, 99999, d["offset"]))
        self.W.fetch_workday({**self.TOK, "max_pages": 2})
        self.assertEqual(self.W.WD_TRUNCATED, [])

    # ---- the cost argument -------------------------------------------

    def test_one_tenant_is_one_task_so_the_burst_falls(self):
        """The fan-out was the trigger: 50 tenants x 13 terms is 650 requests
        a run before paging. One task a tenant is 50, and the per-tenant
        semaphore sees 1 concurrent request instead of 13."""
        self.assertEqual(len(adapters.expand("workday", dict(self.TOK))), 1)


class TestDigestFooterSeparatesChallengeFromDeath(unittest.TestCase):
    """A bot challenge and a dead token look identical and need opposite
    remedies.

    board_health split them on 2026-11-21; the sweep footer did not, so on
    2026-11-24 a Workday-only sweep filed 19 challenged tenants under
    "Dead boards - run discover.py --verify --add". Following that advice
    would have re-pointed or pruned forty working boards whose tokens were
    never the problem. These tests read the source because the footer is
    assembled inside main(); the string is the contract.
    """

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            cls.src = fh.read()

    def test_the_footer_splits_on_the_cloudflare_marker(self):
        ch = "- workday/RBC: HTTPError HTTP Error 429: Too Many Requests (cf-mitigated: challenge)"
        slow = "- greenhouse/acme: HTTPError HTTP Error 429: Too Many Requests"
        gone = "- greenhouse/goose: HTTPError HTTP Error 404: Not Found"
        self.assertEqual(jr.split_errors([ch, slow, gone]),
                         ([gone], [ch], [slow]))
        self.assertIn("dead, challenged, slowed = split_errors(errors)",
                      self.src)

    def test_only_genuinely_dead_boards_get_the_prune_instruction(self):
        """The prune advice must be attached to `dead`, never to the whole
        error list."""
        i = self.src.index("Dead boards — run `discover.py --verify --add`")
        window = self.src[i - 200:i + 200]
        self.assertIn("if dead:", window)
        self.assertIn("for e in dead", window)

    def test_the_challenge_block_says_not_to_prune(self):
        i = self.src.index("BOT CHALLENGE")
        window = self.src[i:i + 400]
        self.assertIn("Do NOT prune", window)
        self.assertIn("pacing", window.lower())
        self.assertIn("for e in challenged", window)

    def test_the_marker_comes_from_fetchcore_not_a_literal(self):
        """fetchcore owns the header name and req() is what stamps it onto the
        error. A second copy of the string here would drift."""
        self.assertRegex(self.src, r"from fetchcore import [^\n]*\bCF_MITIGATED\b")
        self.assertEqual(fc.CF_MITIGATED, "cf-mitigated")

    def test_board_health_and_the_digest_agree_on_the_marker(self):
        """Two readers, one truth. If these drift, one of them silently stops
        recognising a challenge."""
        with open(os.path.join(HERE, "board_health.py")) as fh:
            bh_src = fh.read()
        self.assertIn('CHALLENGE_MARK = "cf-mitigated"', bh_src)
        self.assertEqual(fc.CF_MITIGATED, "cf-mitigated")


class _Err(Exception):
    """An HTTPError-shaped stand-in: the adapter triages on .code, exactly as
    board_health does, so a bare code is all a test needs to carry."""

    def __init__(self, code):
        super().__init__(f"HTTP Error {code}")
        self.code = code


class TestPendingDescriptions(unittest.TestCase):
    """A posting whose description would not load used to be scored on its
    title, claimed in `seen` and never tried again. BMO's "AI & Agentic
    Platform DevOps Engineer" scored 14 that way against a threshold of 15,
    and 82 with its description. These run the real main()."""

    JD = ("kubernetes terraform aws github actions grafana prometheus "
          "helm ci/cd python docker")

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.db = os.path.join(self.d, "t.sqlite3")
        self.track = os.path.join(self.d, "apps.md")
        self.pushed = []
        self.asked = []

    def _job(self, title="DevOps Engineer II", url="https://x/1", **kw):
        kw.setdefault("age", 1)
        return fc.job("fake", "Acme", title, "Toronto, ON", url,
                      hyd=("fakeplat", "a", 1), **kw)

    def _http(self, code, body=b"<html>"):
        import io
        import urllib.error
        return urllib.error.HTTPError("https://x", code, "no", {},
                                      io.BytesIO(body))

    def _sweep(self, jobs, answer, extra=(), cfg=None, lane="full"):
        """answer: None = description loads, an exception = it does not."""
        import contextlib
        import io
        tpath = os.path.join(self.d, "targets.json")
        with open(tpath, "w") as fh:
            json.dump({"fake": ["b"], "devops_vendors": [], **(cfg or {})}, fh)
        use = tpath
        if lane == "fast":
            use = os.path.join(self.d, "fast.json")
            with open(use, "w") as fh:
                json.dump({"fake": ["b"], "devops_vendors": []}, fh)
        keep = (jr.DB, jr.TARGETS, sys.argv, jr.notify, jr.ntfy_topic)
        realh = dict(adapters.HYDRATORS)

        def hyd(j, kind):
            self.asked.append(j["url"])
            assert isinstance(kind, tuple), "a revived job must keep its shape"
            if answer is not None:
                raise answer
            j["blob"] += " " + self.JD
        adapters.ADAPTERS["fake"] = lambda tok: [dict(j) for j in jobs]
        adapters.HYDRATORS["fakeplat"] = hyd
        try:
            jr.DB, jr.TARGETS = self.db, tpath
            jr.ntfy_topic = lambda: "t"
            jr.notify = lambda js, tp: self.pushed.extend(js) or len(js)
            sys.argv = ["job_radar.py", "--targets", use, "--notify",
                        "--track", "--track-file", self.track, *extra]
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                jr.main()
            return buf.getvalue()
        finally:
            adapters.ADAPTERS.pop("fake", None)
            adapters.HYDRATORS.clear()
            adapters.HYDRATORS.update(realh)
            jr.DB, jr.TARGETS, sys.argv, jr.notify, jr.ntfy_topic = keep

    def _sql(self, q, *args):
        c = sqlite3.connect(self.db)
        try:
            with c:
                return c.execute(q, args).fetchall()
        finally:
            c.close()

    def _state(self):
        return (self._sql("SELECT count(*) FROM seen")[0][0],
                self._sql("SELECT count(*) FROM pending_jd")[0][0])

    def _age(self, hours, tries):
        from datetime import timedelta
        t = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        self._sql("UPDATE pending_jd SET first_miss=?, found=?, tries=?",
                  t, t, tries)

    def _tracker(self):
        if not os.path.exists(self.track):
            return ""
        with open(self.track) as fh:
            return fh.read()

    def test_the_bmo_case(self):
        out = self._sweep([self._job()], self._http(429))
        self.assertEqual(self._state(), (0, 1), "held, and NOT claimed")
        self.assertEqual(self.pushed, [])
        self.assertIn("1 waiting for a description", out)
        self.assertIn("DevOps Engineer II", out, "held is not hidden")
        self._sweep([self._job()], None)
        self.assertEqual(self._state(), (1, 0))
        self.assertGreater(self.pushed[0]["score"], 25)
        self.assertIn("https://x/1", self._tracker())

    def test_it_is_retried_even_when_the_board_read_misses_it(self):
        self._sweep([self._job()], self._http(429))
        self._sweep([], None)
        self.assertEqual([j["url"] for j in self.pushed], ["https://x/1"])
        live = self._sql("SELECT count(*) FROM live")[0][0]
        self.assertEqual(live, 1, "only the first sweep really listed it")

    def test_tries_accumulate_and_the_clock_does_not_restart(self):
        self._sweep([self._job()], self._http(429))
        first = self._sql("SELECT first_miss FROM pending_jd")
        self._sweep([self._job()], self._http(429))
        self._sweep([], self._http(429))
        self.assertEqual(self._sql("SELECT tries FROM pending_jd"), [(3,)])
        self.assertEqual(self._sql("SELECT first_miss FROM pending_jd"), first)

    def test_after_a_day_it_is_filed_below_the_threshold_and_labelled(self):
        self._sweep([self._job()], self._http(429))
        self._age(25, 7)
        out = self._sweep([], self._http(429))
        self.assertEqual(self._state(), (1, 0))
        self.assertEqual(len(self.pushed), 1)
        self.assertLess(self.pushed[0]["score"], 15)
        self.assertIn("https://x/1", self._tracker())
        self.assertIn("score is title only", self._tracker())
        self.assertIn("score is title only", out)

    def test_the_clock_alone_is_not_enough(self):
        """The VM was off for a day: nobody has really retried it yet."""
        self._sweep([self._job()], self._http(429))
        self._age(30, 1)
        self._sweep([], self._http(429))
        self.assertEqual(self._state(), (0, 1))

    def test_a_title_already_over_the_line_does_not_wait(self):
        self._sweep([self._job("Associate DevOps Engineer")], self._http(429))
        self.assertEqual(self._state(), (1, 0))
        self.assertGreaterEqual(self.pushed[0]["score"], 15)
        self.assertIn("score is title only", self._tracker())

    def test_a_withdrawn_posting_is_let_go_and_named(self):
        self._sweep([self._job()], self._http(429))
        out = self._sweep([], self._http(403, b'{"errorCode":"S22"}'))
        self.assertEqual(self._state(), (1, 0))
        self.assertEqual(self.pushed, [])
        self.assertIn("Closed before a description", out)

    def test_a_plain_403_is_not_a_withdrawal(self):
        self._sweep([self._job()], self._http(429))
        self._sweep([], self._http(403))
        self.assertEqual(self._state(), (0, 1))
        self._sweep([], self._http(403, b'{"errorCode":"S99"}'))
        self.assertEqual(self._state(), (0, 1))

    def test_a_paced_or_paused_platform_is_not_asked(self):
        self._sweep([self._job()], self._http(429))
        self._sql("UPDATE pending_jd SET platform='workday'")
        self.asked.clear()
        off = [(datetime.now().hour + 12) % 24]
        self._sweep([], None, cfg={
            "workday": [], jr.PACE_KEY: {"workday": {"hours": off}}})
        self.assertEqual(self.asked, [], "a held job must not bypass _cadence")
        self.assertEqual(self._state(), (0, 1))

    def test_a_broken_held_record_is_skipped_not_fatal(self):
        """2026-12-18: a hand-queued row with no `bucket` raised KeyError in
        the geo filter and the whole sweep died with it."""
        self._sweep([self._job()], self._http(429))
        self._sweep([self._job(url="https://x/2")], self._http(429))
        self._age(30, 5)
        (p,), = self._sql("SELECT payload FROM pending_jd WHERE url='https://x/1'")
        j = json.loads(p)
        for k in ("bucket", "provinces", "arrangement"):
            j.pop(k, None)
        self._sql("UPDATE pending_jd SET payload=? WHERE url='https://x/1'",
                  json.dumps(j))
        self._sql("UPDATE pending_jd SET payload='{not json' "
                  "WHERE url='https://x/2'")
        out = self._sweep([], None)
        # the one missing only derived fields is rebuilt and filed
        self.assertEqual([x["url"] for x in self.pushed], ["https://x/1"])
        # the unreadable one is named, left queued, and nothing crashed
        self.assertIn("unreadable record", out)
        self.assertIn("https://x/2", out)
        self.assertEqual(self._state(), (1, 1))

    def test_the_fast_lane_does_not_revive(self):
        self._sweep([self._job()], self._http(429))
        self.asked.clear()
        self._sweep([], None, lane="fast")
        self.assertEqual(self.asked, [])
        self.assertEqual(self._state(), (0, 1))

    def test_reporting_runs_leave_it_alone(self):
        self._sweep([self._job()], self._http(429))
        self._sweep([self._job()], None, extra=("--all", "--no-claim"))
        self.assertEqual(self._state(), (0, 1))
        # and a report still SHOWS a posting it could not describe
        out = self._sweep([self._job()], self._http(429),
                          extra=("--all", "--no-claim"))
        self.assertIn("1 shown", out)
        self.assertNotIn("waiting for a description", out)

    def test_waiting_does_not_age_a_posting_out(self):
        self._sweep([self._job(age=29)], self._http(429))
        self._age(72, 3)
        self._sweep([self._job(age=32)], None)
        self.assertEqual(len(self.pushed), 1)

    def test_but_one_that_was_always_too_old_is_still_dropped(self):
        self._sweep([self._job(age=None)], self._http(429))
        self._age(72, 3)
        real = self._job(age=231)
        self._sweep([], None)          # control: undated stays in
        self.assertEqual(len(self.pushed), 1)
        self._sweep([real], None)
        self.assertEqual(len(self.pushed), 1)

    def test_claimed_elsewhere_means_done(self):
        """Two lanes can overlap: one claims while the other is failing."""
        self._sweep([self._job()], self._http(429))
        self._sql("INSERT INTO seen VALUES('https://x/1','t','c','n')")
        self._sweep([self._job()], self._http(429))
        self.assertEqual(self._state(), (1, 0))
        self.assertEqual(self.pushed, [])

    def test_hold_never_re_holds_a_claimed_posting(self):
        import pending
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE seen(url TEXT PRIMARY KEY, a, b, c)")
        pending.ensure(c)
        c.execute("INSERT INTO seen VALUES('https://x/1','','','')")
        pending.hold(c, self._job(), "2026-12-17T00:00:00+00:00")
        self.assertEqual(
            c.execute("SELECT count(*) FROM pending_jd").fetchone()[0], 0)

    def test_stuck_is_reported(self):
        import pending
        rows = {"u": {"first_miss": "2026-12-01T00:00:00+00:00"}}
        self.assertTrue(pending.stuck(rows, "2026-12-05T00:00:00+00:00"))
        self.assertFalse(pending.stuck(rows, "2026-12-02T00:00:00+00:00"))

    def test_a_workday_200_without_a_posting_counts_as_a_miss(self):
        from adapters import workday
        was = workday.req
        workday.req = lambda url: {}
        try:
            with self.assertRaises(ValueError):
                workday.hydrate({"blob": "", "location": ""}, ("workday", "u"))
        finally:
            workday.req = was


class TestRetryOfBoardsNotReadInFull(unittest.TestCase):
    """Found 2026-12-19. The morning check said 13 of 59 Workday boards "did
    NOT answer", from a snapshot 33 hours old, and the sweeps had no record of
    their own. Over three days seven boards went 36 hours or more between
    reads. And "no error" was not "read": a challenged tenant is silent when
    any one of its 13 terms gets through.

    So each sweep records full / part / refused per board, and in a
    `retry_hours` hour only the boards not read in full are asked again.
    """

    T0 = "2026-12-19T17:07:00+00:00"

    # ---- what counts as a full read ---------------------------------

    def outcomes(self, wd_reads, terms=None, failed=()):
        names = sorted({n for n, _, _ in wd_reads} | set(failed) |
                       set(terms or {}))
        return reads.workday_outcomes(names, wd_reads, terms or {},
                                      set(failed))

    def test_the_empty_query_read_is_full(self):
        got = self.outcomes([("A", "full", "12 rows")])
        self.assertEqual(got["A"][0], reads.FULL)

    def test_an_error_is_refused_whatever_else_was_noted(self):
        got = self.outcomes([("A", "keywords", "full read refused HTTP 429")],
                            {"A": (0, 13)}, failed={"A"})
        self.assertEqual(got["A"][0], reads.REFUSED)

    def test_two_terms_of_thirteen_is_part_and_says_so(self):
        got = self.outcomes([("A", "keywords", "full read refused HTTP 429")],
                            {"A": (2, 13)})
        self.assertEqual(got["A"][0], reads.PART)
        self.assertIn("2 of 13", got["A"][1])

    def test_all_terms_after_a_refused_full_read_is_still_part(self):
        """The keyword read is a strict subset of the full one - UBC 29 jobs
        against 123 - so thirteen answers are not the board."""
        got = self.outcomes([("A", "keywords", "full read refused HTTP 429")],
                            {"A": (13, 13)})
        self.assertEqual(got["A"][0], reads.PART)

    def test_a_board_too_big_to_page_is_full_on_every_term(self):
        """PwC and CIBC are only ever read by keyword. Calling that PART
        would retry them three times a day for nothing."""
        why = "board too big to page (2000 rows)"
        self.assertEqual(self.outcomes([("A", "keywords", why)],
                                       {"A": (13, 13)})["A"][0], reads.FULL)
        self.assertEqual(self.outcomes([("A", "keywords", why)],
                                       {"A": (12, 13)})["A"][0], reads.PART)

    def test_a_board_the_adapter_said_nothing_about_is_not_full(self):
        got = reads.workday_outcomes(["A"], [], {}, set())
        self.assertEqual(got["A"][0], reads.PART)

    def test_the_last_note_on_a_tenant_wins(self):
        got = self.outcomes([("A", "keywords", "full read refused HTTP 429"),
                             ("A", "full", "3 rows")], {"A": (1, 13)})
        self.assertEqual(got["A"][0], reads.FULL)

    def test_a_plain_platform_answered_or_did_not(self):
        got = reads.plain_outcomes(["A", "B"], {"B"})
        self.assertEqual((got["A"][0], got["B"][0]),
                         (reads.FULL, reads.REFUSED))

    def test_the_keyword_read_counts_the_terms_that_answered(self):
        W = adapters.platform("workday")
        keep = W.req
        W.WD_TERMS.clear()
        W._WD_FACET_CACHE.clear()
        n = {"i": 0}

        def r(url, data=None, **kw):
            q = (data or {}).get("searchText")
            if q == "":
                raise _Err(429)
            n["i"] += 1
            if n["i"] % 2:
                raise _Err(429)
            return {"total": 1, "jobPostings": [
                {"title": "x", "externalPath": f"/job/T/{q}",
                 "postedOn": "Posted Today", "locationsText": "Toronto, ON"}]}
        try:
            W.req = r
            W.fetch_workday({"name": "T", "tenant": "t", "cluster": "wd3",
                             "site": "s", "country_facet": "Country"})
        finally:
            W.req = keep
            W.WD_READS.clear()
        asked = len(W.WD_QUERIES)
        self.assertEqual(W.WD_TERMS["T"], (asked // 2, asked))

    def test_every_term_refused_still_leaves_a_count(self):
        W = adapters.platform("workday")
        keep = W.req
        W.WD_TERMS.clear()

        def r(url, data=None, **kw):
            raise _Err(429)
        try:
            W.req = r
            with self.assertRaises(Exception):
                W.fetch_workday({"name": "T", "tenant": "t", "cluster": "wd3",
                                 "site": "s", "country_facet": "Country"})
        finally:
            W.req = keep
            W.WD_READS.clear()
        self.assertEqual(W.WD_TERMS["T"], (0, len(W.WD_QUERIES)))

    # ---- the record --------------------------------------------------

    def db(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "t.sqlite3")
        return path, sqlite3.connect(path)

    def test_a_full_read_moves_all_three_times(self):
        path, c = self.db()
        reads.record(c, "workday", {"A": (reads.FULL, "9 rows")}, self.T0)
        c.commit()
        row = reads.load(path)["workday/A"]
        self.assertEqual((row["last_try"], row["last_any"], row["last_full"]),
                         (self.T0,) * 3)
        self.assertEqual(row["platform"], "workday")

    def test_a_part_read_leaves_the_last_full_read_where_it_was(self):
        path, c = self.db()
        later = "2026-12-19T21:07:00+00:00"
        reads.record(c, "workday", {"A": (reads.FULL, "")}, self.T0)
        reads.record(c, "workday", {"A": (reads.PART, "2 of 13 terms")}, later)
        c.commit()
        row = reads.load(path)["workday/A"]
        self.assertEqual((row["last_try"], row["last_any"], row["last_full"]),
                         (later, later, self.T0))
        self.assertIn("2 of 13", row["detail"])

    def test_a_refusal_moves_only_the_attempt(self):
        path, c = self.db()
        later = "2026-12-19T21:07:00+00:00"
        reads.record(c, "workday", {"A": (reads.PART, "")}, self.T0)
        reads.record(c, "workday", {"A": (reads.REFUSED, "")}, later)
        c.commit()
        row = reads.load(path)["workday/A"]
        self.assertEqual((row["last_try"], row["last_any"], row["last_full"]),
                         (later, self.T0, None))

    def test_a_missing_database_is_nothing_known_not_a_crash(self):
        self.assertEqual(reads.load("/nonexistent/x.sqlite3"), {})

    # ---- who gets another try ----------------------------------------

    NOW = datetime(2026, 12, 19, 19, 7, tzinfo=timezone.utc)

    def row(self, tried, full=None):
        return {"workday/A": {"last_try": tried, "last_full": full}}

    def again(self, rows):
        return reads.to_retry(rows, "workday", ["A"], self.NOW)

    def test_a_board_read_in_full_last_time_is_left_alone(self):
        self.assertEqual(self.again(self.row(self.T0, self.T0)), set())

    def test_a_board_not_read_in_full_is_retried(self):
        self.assertEqual(self.again(self.row(self.T0)), {"A"})

    def test_an_old_full_read_does_not_excuse_a_newer_miss(self):
        self.assertEqual(
            self.again(self.row(self.T0, "2026-12-18T17:07:00+00:00")), {"A"})

    def test_only_once_in_a_clock_hour(self):
        """The daily lane runs at :07 and :37. Without this a retry hour is
        two more attempts per board and the day's ceiling is wrong."""
        self.assertEqual(self.again(self.row("2026-12-19T19:00:00+00:00")),
                         set())
        self.assertEqual(self.again(self.row("2026-12-19T18:59:59+00:00")),
                         {"A"})

    def test_a_board_never_recorded_is_not_retried(self):
        self.assertEqual(self.again({}), set())
        self.assertEqual(self.again({"workday/A": {"last_try": None,
                                                   "last_full": None}}), set())

    def test_an_unreadable_row_is_left_alone(self):
        self.assertEqual(self.again(self.row("yesterday-ish")), set())

    def test_the_platform_is_part_of_the_key(self):
        rows = {"oracle/A": {"last_try": self.T0, "last_full": None}}
        self.assertEqual(self.again(rows), set())

    # ---- retry_hours in the config -----------------------------------

    def at(self, hour):
        return datetime(2026, 12, 19, hour, 7).astimezone()

    def cfg(self, **spec):
        return {"_cadence": {"workday": {"hours": [7, 11], **spec}}}

    def test_in_a_retry_hour_the_platform_is_named(self):
        tg = self.cfg(retry_hours=[9, 13])
        self.assertEqual(jr.retry_sources(tg, self.at(9)), ({"workday"}, []))
        self.assertEqual(jr.retry_sources(tg, self.at(10)), (set(), []))

    def test_no_retry_hours_means_no_retries_and_no_complaint(self):
        self.assertEqual(jr.retry_sources(self.cfg(), self.at(9)), (set(), []))
        self.assertEqual(jr.retry_sources({}, self.at(9)), (set(), []))
        self.assertEqual(jr.retry_sources({"_cadence": []}, self.at(9)),
                         (set(), []))

    def test_a_malformed_list_sends_nothing_and_complains(self):
        """The opposite of how `hours` fails: slots are coverage and fail
        toward polling, a retry is extra requests and must not go out on a
        typo."""
        for bad in ("9", [], [9, "13"], [24], [True], None, [-1]):
            live, probs = jr.retry_sources(self.cfg(retry_hours=bad),
                                           self.at(9))
            self.assertEqual(live, set(), bad)
            self.assertEqual(len(probs), 1, bad)
            self.assertIn("NOT retrying", probs[0])

    def test_a_retry_hour_is_one_attempt_and_a_slot_hour_is_two(self):
        self.assertEqual(jr.polls_per_day({"hours": [7, 11, 15, 19]}), 8)
        self.assertEqual(jr.polls_per_day(
            {"hours": [7, 11, 15, 19], "retry_hours": [9, 13, 17]}), 11)
        self.assertEqual(jr.polls_per_day({"hours": [7]}, 3), 3)
        for none in ({}, {"hours": []}, {"hours": "7"}, None, "x"):
            self.assertIsNone(jr.polls_per_day(none))
        self.assertEqual(jr.polls_per_day({"hours": [7], "retry_hours": "9"}),
                         2)

    def test_the_live_day_ceiling_counts_the_retries(self):
        with open(jr.TARGETS) as fh:
            tg = json.load(fh)
        polls = jr.polls_per_day(tg["_cadence"]["workday"])
        self.assertEqual(tg["_accepted"]["workday"]["ceiling_per_day"],
                         len(tg["workday"]) * polls)

    def test_prose_keys_are_not_platforms(self):
        tg = {"_cadence": {"_note": "words", "workday": {"hours": [7]}}}
        self.assertEqual(jr.retry_sources(tg, self.at(9)), (set(), []))

    def test_the_live_config_retries_between_its_slots(self):
        with open(jr.TARGETS) as fh:
            tg = json.load(fh)
        spec = tg["_cadence"]["workday"]
        self.assertEqual(jr.retry_sources(tg, self.at(9))[1], [])
        self.assertTrue(spec["retry_hours"])
        self.assertFalse(set(spec["retry_hours"]) & set(spec["hours"]),
                         "a retry hour that is also a slot does nothing")

    # ---- the sweep ---------------------------------------------------

    def sweep(self, d, hours, retry_hours, fetch, *extra):
        """One run of main() against a paced fake platform with boards A, B
        and C. -> (stdout, [boards fetched])."""
        tpath = os.path.join(d, "targets.json")
        cad = {"hours": hours}
        if retry_hours is not None:
            cad["retry_hours"] = retry_hours
        with open(tpath, "w") as fh:
            json.dump({"fake": ["A", "B", "C"], "devops_vendors": [],
                       "_cadence": {"fake": cad}}, fh)
        asked = []

        def f(tok):
            asked.append(tok)
            return fetch(tok)
        keep = (jr.DB, jr.TARGETS, sys.argv)
        adapters.ADAPTERS["fake"] = f
        try:
            jr.DB, jr.TARGETS = os.path.join(d, "t.sqlite3"), tpath
            sys.argv = ["job_radar.py", "--targets", tpath,
                        "--min-score", "0", *extra]
            with contextlib.redirect_stdout(io.StringIO()) as buf, \
                    contextlib.redirect_stderr(io.StringIO()):
                jr.main()
        finally:
            adapters.ADAPTERS.pop("fake", None)
            jr.DB, jr.TARGETS, sys.argv = keep
        return buf.getvalue(), sorted(asked)

    @staticmethod
    def b_refuses(tok):
        if tok == "B":
            raise RuntimeError("HTTP Error 429")
        return []

    @staticmethod
    def job(tok):
        return [fc.job("fake", "Acme", "DevOps Engineer", "Toronto, ON",
                       f"https://x/{tok}", age=1)] if tok == "B" else []

    def age(self, d, hours=2):
        """Push every recorded time back, as if the last sweep was earlier."""
        c = sqlite3.connect(os.path.join(d, "t.sqlite3"))
        for col in ("last_try", "last_any", "last_full"):
            for board, v in c.execute(
                    f"SELECT board, {col} FROM board_reads").fetchall():
                if v:
                    new = (datetime.fromisoformat(v)
                           - timedelta(hours=hours)).isoformat()
                    c.execute(f"UPDATE board_reads SET {col}=? WHERE board=?",
                              (new, board))
        c.commit()
        c.close()

    def rows(self, d):
        return reads.load(os.path.join(d, "t.sqlite3"))

    def hours(self):
        h = datetime.now().astimezone().hour
        return h, (h + 5) % 24

    def test_a_slot_poll_records_what_each_board_gave(self):
        d = tempfile.mkdtemp()
        now, _ = self.hours()
        _, asked = self.sweep(d, [now], None, self.b_refuses)
        self.assertEqual(asked, ["A", "B", "C"])
        r = self.rows(d)
        self.assertEqual(set(r), {"fake/A", "fake/B", "fake/C"})
        self.assertEqual(r["fake/A"]["last_full"], r["fake/A"]["last_try"])
        self.assertIsNone(r["fake/B"]["last_full"])
        self.assertIsNone(r["fake/B"]["last_any"])
        self.assertTrue(r["fake/B"]["last_try"])

    def test_a_retry_hour_asks_only_the_board_that_was_refused(self):
        d = tempfile.mkdtemp()
        now, other = self.hours()
        self.sweep(d, [now], None, self.b_refuses)
        self.age(d)
        out, asked = self.sweep(d, [other], [now], self.job)
        self.assertEqual(asked, ["B"])
        self.assertIn("Retried", out)
        self.assertIn("fake: 1 boards — 1 now read in full, 0 in part, "
                      "0 refused again", out)
        # the two that were not asked are still reported as skipped
        self.assertIn("fake: 2 boards, polls at", out)
        r = self.rows(d)
        self.assertEqual(r["fake/B"]["last_full"], r["fake/B"]["last_try"])
        # and the posting it carried went through the normal pipeline
        c = sqlite3.connect(os.path.join(d, "t.sqlite3"))
        self.assertEqual(c.execute("SELECT url FROM seen").fetchall(),
                         [("https://x/B",)])

    def test_the_second_run_of_a_retry_hour_does_not_ask_again(self):
        d = tempfile.mkdtemp()
        now, other = self.hours()
        self.sweep(d, [now], None, self.b_refuses)
        self.age(d)
        _, first = self.sweep(d, [other], [now], self.b_refuses)
        out, second = self.sweep(d, [other], [now], self.b_refuses)
        self.assertEqual((first, second), (["B"], []))
        self.assertNotIn("Retried", out)
        self.assertIn("fake: 3 boards, polls at", out)

    def test_a_board_refused_again_is_counted_and_stays_on_the_list(self):
        d = tempfile.mkdtemp()
        now, other = self.hours()
        self.sweep(d, [now], None, self.b_refuses)
        self.age(d)
        out, _ = self.sweep(d, [other], [now], self.b_refuses)
        self.assertIn("0 now read in full, 0 in part, 1 refused again", out)
        self.age(d)
        _, asked = self.sweep(d, [other], [now], self.b_refuses)
        self.assertEqual(asked, ["B"])

    def test_outside_a_retry_hour_a_paced_platform_is_not_touched(self):
        d = tempfile.mkdtemp()
        now, other = self.hours()
        self.sweep(d, [now], None, self.b_refuses)
        self.age(d)
        for retry in (None, [other]):
            out, asked = self.sweep(d, [other], retry, self.job)
            self.assertEqual(asked, [])
            self.assertIn("fake: 3 boards, polls at", out)

    def test_a_reporting_run_neither_records_nor_retries(self):
        """--all and --no-claim file nothing, so a board they read has not
        had its postings handled and must not be marked as read."""
        d = tempfile.mkdtemp()
        now, other = self.hours()
        for flag in ("--no-claim", "--all"):
            _, asked = self.sweep(d, [now], None, self.b_refuses, flag)
            self.assertEqual(asked, ["A", "B", "C"])
            self.assertEqual(self.rows(d), {}, flag)
        self.sweep(d, [now], None, self.b_refuses)
        self.age(d)
        before = self.rows(d)
        for flag in ("--no-claim", "--all"):
            _, asked = self.sweep(d, [other], [now], self.job, flag)
            self.assertEqual(asked, [], flag)
        self.assertEqual(self.rows(d), before)

    def test_a_malformed_retry_list_is_said_in_the_footer(self):
        d = tempfile.mkdtemp()
        now, other = self.hours()
        self.sweep(d, [now], None, self.b_refuses)
        self.age(d)
        out, asked = self.sweep(d, [other], "nine", self.job)
        self.assertEqual(asked, [])
        self.assertIn("`retry_hours` is malformed", out)

    def test_an_unpaced_platform_is_not_recorded(self):
        d = tempfile.mkdtemp()
        tpath = os.path.join(d, "targets.json")
        with open(tpath, "w") as fh:
            json.dump({"fake": ["A"], "devops_vendors": []}, fh)
        keep = (jr.DB, jr.TARGETS, sys.argv)
        adapters.ADAPTERS["fake"] = lambda tok: []
        try:
            jr.DB, jr.TARGETS = os.path.join(d, "t.sqlite3"), tpath
            sys.argv = ["job_radar.py", "--targets", tpath]
            with contextlib.redirect_stdout(io.StringIO()):
                jr.main()
        finally:
            adapters.ADAPTERS.pop("fake", None)
            jr.DB, jr.TARGETS, sys.argv = keep
        self.assertEqual(self.rows(d), {})

    # ---- the morning check -------------------------------------------

    RN = datetime(2026, 12, 19, 22, 0, tzinfo=timezone.utc)

    def test_the_report_names_boards_with_no_full_read_in_a_day(self):
        rows = {
            "workday/A": {"last_full": "2026-12-19T21:00:00+00:00",
                          "last_any": "2026-12-19T21:00:00+00:00"},
            "workday/B": {"last_full": "2026-12-18T09:00:00+00:00",
                          "last_any": "2026-12-19T17:00:00+00:00"},
            "workday/C": {"last_full": None,
                          "last_any": "2026-12-19T21:30:00+00:00"},
        }
        L = reads.report(rows, {"workday": ["A", "B", "C", "D"]}, self.RN)
        text = "\n".join(L)
        self.assertIn("workday: 1 of 4 boards read in full in the last 24h",
                      text)
        late = [l.split()[0] for l in L[2:]]
        # never-read first, then the oldest full read
        self.assertEqual(late, ["C", "D", "B"])
        self.assertRegex(text, r"B\s+in full\s+37h ago\s+in part\s+5h ago")
        self.assertRegex(text, r"C\s+in full\s+never\s+in part\s+<1h ago")
        self.assertRegex(text, r"D\s+in full\s+never\s+in part\s+never")
        self.assertNotRegex(text, r"\n\s+A\s")

    def test_a_board_at_exactly_a_day_is_not_late(self):
        rows = {"workday/A": {"last_full": "2026-12-18T22:00:00+00:00",
                              "last_any": None}}
        L = reads.report(rows, {"workday": ["A"]}, self.RN)
        self.assertEqual(len(L), 1)
        self.assertIn("1 of 1", L[0])

    def test_nothing_recorded_yet_is_said_plainly(self):
        L = reads.report({}, {"workday": ["A", "B"]}, self.RN)
        self.assertEqual(len(L), 1)
        self.assertIn("no sweep has recorded a read yet (2 boards)", L[0])

    def test_the_snapshot_line_says_how_old_it_is(self):
        import selftest
        now = datetime(2026, 12, 19, 22, 0, tzinfo=timezone.utc)
        s = selftest.snapshot_age("2026-12-18T12:53:09+00:00", now)
        self.assertIn("taken 33h ago", s)
        self.assertTrue(s.endswith("STALE"))
        fresh = selftest.snapshot_age("2026-12-19T12:53:09+00:00", now)
        self.assertIn("taken 9h ago", fresh)
        self.assertNotIn("STALE", fresh)
        self.assertEqual(selftest.snapshot_age(None, now), "never taken")
        self.assertIn("unreadable", selftest.snapshot_age("soon", now))

    def test_the_morning_check_prints_both(self):
        with open(os.path.join(HERE, "morning_check.sh")) as fh:
            src = fh.read()
        self.assertIn("selftest.snapshot_age(taken)", src)
        self.assertIn("python3 reads.py", src)


def _tracker_body(*jobs):
    """A tracker file holding `jobs`: dicts with num, company, title,
    location, source, url, and optionally status and found."""
    rows, blocks = [], []
    for j in jobs:
        rows.append(f"| {j['num']} | {j['company']} | {j['title']} | "
                    f"{j['location']} | 2026-12-01 | — | 14 | | "
                    f"`{j.get('status', 'toapply')}` | Read the JD |")
        day = j.get("found", "2026-12-10")
        found = f"- **Found:** {day}\n" if day else ""
        blocks.append(
            f"\n## {j['num']}. {j['company']} - {j['title']}\n\n"
            f"- **Apply:** {j['url']}\n"
            f"- **Location:** {j['location']} - bucket `ON`\n"
            f"- **Level:** mid · **Score:** 14 · **ATS:** {j['source']}\n"
            f"{found}\n---\n")
    return (jr.TRACKER_HEADER + "\n".join(rows) + "\n" + "".join(blocks)
            + jr.TRACKER_FOOTER)


LI = "https://www.linkedin.com/jobs/view/"


def _li(num, jid, company="Acme Corp", title="DevOps Engineer",
        location="Toronto, ON", **kw):
    return {"num": num, "company": company, "title": title,
            "location": location, "source": "linkedin.com",
            "url": f"{LI}{jid}", **kw}


class TestLinkedInReposts(unittest.TestCase):
    """A mailed job you already have, arriving under a new LinkedIn number.

    Measured on the tracker as it stood on 2026-12-20: 249 of 542 rows came
    from LinkedIn mail and 41 of them repeated a company and title already
    there. Every check the lane had was by link, and LinkedIn gives a repost a
    new one. Replayed through same_job, 28 of the 41 are reposts and 13 name a
    different place and stay separate jobs.
    """

    TODAY = datetime(2026, 12, 20).date()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "seen.sqlite3")
        self.conn = sqlite3.connect(self.db)
        self.conn.execute("CREATE TABLE dismissed(url TEXT PRIMARY KEY, at TEXT)")
        self.conn.execute("CREATE TABLE tracked_live(url TEXT PRIMARY KEY, "
                          "state TEXT)")
        reposts.ensure(self.conn)

    def tearDown(self):
        self.conn.close()

    # ---- what makes two rows one job --------------------------------------
    def test_a_row_with_no_employer_is_never_a_repost(self):
        """Mail that names no employer is filed under its SOURCE. Matching on
        that would merge every unnamed "DevOps Engineer"."""
        self.assertIsNone(reposts.job_key({"company": "", "title": "DevOps"}))
        self.assertIsNone(reposts.job_key({"company": None, "title": "DevOps"}))
        self.assertIsNone(reposts.job_key({"company": "Acme", "title": ""}))
        nameless = {"company": None, "title": "DevOps Engineer",
                    "location": "Toronto, ON", "source": "linkedin.com"}
        self.assertFalse(reposts.same_job(nameless, dict(nameless)))
        self.assertIsNone(reposts.find(
            nameless, [_li(1, "111", company="Linkedin.com")], []))

    def test_one_publisher_names_one_place_one_way(self):
        for a, b, want in (
                ("Toronto, ON", "Toronto, ON", True),
                ("Toronto, ON", "Toronto, ON (Hybrid)", True),
                ("Toronto", "Toronto, ON", True),
                ("not stated", "not stated", True),
                ("", "", True),
                # A remote req and a city req under one title are two jobs.
                ("Canada", "Toronto, ON", False),
                ("Canada (Remote)", "Calgary, AB", False),
                ("", "Toronto, ON", False),
                ("not stated", "Toronto, ON", False),
                ("Toronto, ON", "Calgary, AB", False)):
            with self.subTest(a=a, b=b):
                self.assertEqual(reposts.same_place(a, b), want)
                self.assertEqual(reposts.same_place(b, a), want)

    def test_two_publishers_may_describe_one_req_differently(self):
        """The Deloitte pair the tracker guard was built on: "Canada" from one
        channel, "Toronto, ON, CA" from another. Between publishers the vague
        one still matches; inside one publisher it does not."""
        a = {"company": "Deloitte", "title": "Cloud Engineer",
             "location": "Canada", "source": "linkedin.com"}
        b = {**a, "location": "Toronto, ON, CA", "source": "successfactors"}
        self.assertTrue(reposts.same_job(a, b))
        self.assertFalse(reposts.same_job(a, {**b, "source": "linkedin.com"}))

    def test_employer_and_title_must_both_match(self):
        a = _li(1, "1")
        self.assertTrue(reposts.same_job(a, _li(2, "2")))
        self.assertTrue(reposts.same_job(a, _li(2, "2", company="ACME CORP",
                                                title="DevOps  Engineer")))
        self.assertFalse(reposts.same_job(a, _li(2, "2", company="Acme Labs")))
        self.assertFalse(reposts.same_job(a, _li(2, "2",
                                                 title="Senior DevOps Engineer")))

    # ---- the tracker -------------------------------------------------------
    def test_parse_tracker_rows_reads_the_found_date(self):
        body = _tracker_body(_li(1, "111", found="2026-11-30"),
                             _li(2, "222", found=""))
        got = {r["num"]: r["found"] for r in jr.parse_tracker_rows(body)}
        self.assertEqual(got, {1: "2026-11-30", 2: ""})

    def test_a_new_number_for_a_tracked_job_is_a_repost(self):
        rows = reposts.tracked(_tracker_body(_li(7, "111")), self.TODAY)
        hit = reposts.find(_li(0, "999"), rows, [])
        self.assertEqual(hit, {"kind": "tracker", "num": 7, "status": "toapply"})
        self.assertIn("row #7", reposts.describe(hit))
        self.assertNotIn("applied", reposts.describe(hit))

    def test_a_repost_of_a_job_you_applied_to_says_so(self):
        rows = reposts.tracked(
            _tracker_body(_li(7, "111", status="applied")), self.TODAY)
        self.assertIn("you already applied",
                      reposts.describe(reposts.find(_li(0, "999"), rows, [])))

    def test_a_different_city_is_a_different_job(self):
        rows = reposts.tracked(_tracker_body(_li(7, "111")), self.TODAY)
        self.assertIsNone(reposts.find(_li(0, "999", location="Calgary, AB"),
                                       rows, []))
        self.assertIsNone(reposts.find(_li(0, "999", location="Canada"),
                                       rows, []))

    def test_a_rejected_or_closed_row_lets_go(self):
        """The same rule append_to_tracker uses: the title reappearing after a
        rejection, or after the posting was found gone, is a new opening."""
        body = _tracker_body(_li(7, "111", status="rejected"),
                             _li(8, "222", title="SRE"),
                             _li(9, "333", title="Platform Engineer"))
        rows = reposts.tracked(body, self.TODAY, closed={f"{LI}222"},
                               dismissed={f"{LI}333"})
        self.assertEqual(rows, [])

    def test_a_tracked_row_lets_go_after_the_window(self):
        body = _tracker_body(_li(1, "1", found="2026-10-21"),      # 60 days
                             _li(2, "2", title="SRE", found="2026-10-20"),
                             _li(3, "3", title="Cloud Engineer", found=""))
        nums = lambda days: [r["num"] for r in
                             reposts.tracked(body, self.TODAY, days)]
        self.assertEqual(nums(60), [1, 3])
        # No Found date: the row is in plain sight, so it keeps its claim.
        self.assertEqual(nums(5), [3])
        self.assertEqual(nums(0), [1, 2, 3])               # 0 = for ever

    # ---- deleted jobs ------------------------------------------------------
    def test_a_deleted_job_is_remembered_for_what_it_was(self):
        self.assertTrue(reposts.remember(self.conn, _li(1, "111"),
                                         "2026-12-20T11:08:35"))
        mem = reposts.deleted(self.conn, self.TODAY)
        self.assertEqual(len(mem), 1)
        hit = reposts.find(_li(0, "999"), [], mem)
        self.assertEqual(hit, {"kind": "deleted", "at": "2026-12-20"})
        self.assertIn("deleted on 2026-12-20", reposts.describe(hit))
        self.assertIsNone(reposts.find(_li(0, "999", title="SRE"), [], mem))

    def test_a_deletion_with_nothing_to_match_on_is_not_recorded(self):
        for row in (None, {}, {"url": "", "company": "A", "title": "B"},
                    {"url": "u", "company": "", "title": "B"},
                    {"url": "u", "company": "A", "title": ""}):
            with self.subTest(row=row):
                self.assertFalse(reposts.remember(self.conn, row, "2026-12-20"))
        self.assertEqual(reposts.deleted(self.conn, self.TODAY), [])

    def test_a_deleted_job_lets_go_after_the_window(self):
        for jid, title, at in (("1", "A", "2026-10-21T09:00:00"),   # 60 days
                               ("2", "B", "2026-10-20T09:00:00"),   # 61
                               ("3", "C", "garbage"),
                               ("4", "D", "")):
            reposts.remember(self.conn, _li(0, jid, title=title), at)
        titles = lambda days: sorted(
            r["title"] for r in reposts.deleted(self.conn, self.TODAY, days))
        self.assertEqual(titles(60), ["A"])
        self.assertEqual(titles(0), ["A", "B"])
        # An unreadable date is never "recent": pushing a repost costs one
        # buzz, holding a job back costs the job.
        self.assertNotIn("C", titles(0))

    def test_no_table_means_nothing_is_remembered(self):
        c = sqlite3.connect(":memory:")
        self.assertEqual(reposts.deleted(c, self.TODAY), [])

    def test_the_tracker_is_asked_before_the_deleted_list(self):
        reposts.remember(self.conn, _li(1, "111"), "2026-12-19")
        rows = reposts.tracked(_tracker_body(_li(7, "222")), self.TODAY)
        hit = reposts.find(_li(0, "999"), rows,
                           reposts.deleted(self.conn, self.TODAY))
        self.assertEqual(hit["kind"], "tracker")

    def test_known_reads_the_tracker_and_the_database_together(self):
        path = os.path.join(self.tmp, "applications.md")
        with open(path, "w") as fh:
            fh.write(_tracker_body(_li(7, "111"), _li(8, "222", title="SRE")))
        self.conn.execute("INSERT INTO tracked_live VALUES(?, 'gone')",
                          (f"{LI}222",))
        reposts.remember(self.conn, _li(1, "333", title="Cloud Engineer"),
                         "2026-12-19")
        rows, mem = reposts.known(self.conn, path, self.TODAY)
        self.assertEqual([r["num"] for r in rows], [7])
        self.assertEqual([r["title"] for r in mem], ["Cloud Engineer"])
        # No tracker file yet is not an error.
        rows, mem = reposts.known(self.conn, path + ".missing", self.TODAY)
        self.assertEqual((rows, len(mem)), ([], 1))

    # ---- inside one run ----------------------------------------------------
    def test_two_numbers_for_one_job_in_one_run_are_merged(self):
        a = {**_li(0, "1"), "score": 14}
        b = {**_li(0, "2"), "score": 16}
        c = {**_li(0, "3", location="Calgary, AB"), "score": 12}
        d = {**_li(0, "4", title="SRE"), "score": 12}
        marked = reposts.merge_run([a, b, c, d])
        self.assertEqual(marked, [a])
        self.assertEqual(a["same_as"], f"{LI}2")       # the better copy stays
        for kept in (b, c, d):
            self.assertNotIn("same_as", kept)

    def test_every_merged_row_has_a_twin_that_was_kept(self):
        rows = [{**_li(0, str(n)), "score": 12 + n % 3} for n in range(6)]
        marked = reposts.merge_run(rows)
        kept = [r for r in rows if "same_as" not in r]
        self.assertEqual((len(kept), len(marked)), (1, 5))
        self.assertTrue(all(m["same_as"] == kept[0]["url"] for m in marked))
        self.assertEqual(kept[0]["score"], max(r["score"] for r in rows))

    # ---- the web app's delete ---------------------------------------------
    def _serve(self, body):
        sv = _mod("sv_reposts", "serve.py")
        path = os.path.join(self.tmp, "applications.md")
        with open(path, "w") as fh:
            fh.write(body)

        class NoLock:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
        sv.FileLock, sv.DB = NoLock, self.db
        return sv, path

    def test_deleting_in_the_web_app_records_what_the_job_was(self):
        sv, path = self._serve(_tracker_body(
            _li(7, "111"), _li(8, "222", title="SRE")))
        self.assertEqual(sv.delete_job(path, f"{LI}111"), (True, "deleted"))
        (row,) = self.conn.execute(
            "SELECT url, company, title, location, source FROM dismissed_job"
        ).fetchall()
        self.assertEqual(row, (f"{LI}111", "Acme Corp", "DevOps Engineer",
                               "Toronto, ON", "linkedin.com"))
        self.assertEqual([u for (u,) in self.conn.execute(
            "SELECT url FROM dismissed")], [f"{LI}111"])
        # The next number LinkedIn gives it is recognised.
        today = datetime.now().date()
        hit = reposts.find(_li(0, "999"), *reposts.known(self.conn, path, today))
        self.assertEqual(hit["kind"], "deleted")
        # The row that was not deleted still claims its own reposts.
        hit = reposts.find(_li(0, "998", title="SRE"),
                           *reposts.known(self.conn, path, today))
        self.assertEqual(hit, {"kind": "tracker", "num": 8, "status": "toapply"})

    def test_a_delete_still_records_the_link_if_the_memory_cannot_be_written(self):
        sv, path = self._serve(_tracker_body(_li(7, "111")))
        with unittest.mock.patch.object(
                reposts, "remember", side_effect=sqlite3.OperationalError("x")):
            self.assertEqual(sv.delete_job(path, f"{LI}111"), (True, "deleted"))
        self.assertEqual([u for (u,) in self.conn.execute(
            "SELECT url FROM dismissed")], [f"{LI}111"])

    # ---- the rows deleted before this existed -------------------------------
    def test_backfill_takes_only_deliberate_deletes_not_yet_remembered(self):
        old = _tracker_body(
            _li(1, "1", title="A"),          # deleted            -> remembered
            _li(2, "2", title="B"),          # still in tracker   -> no
            _li(3, "3", title="C"),          # gone, not dismissed-> no
            _li(4, "4", title="D"),          # already remembered -> no
            _li(5, "5", company="", title="E"))   # nothing to match on
        now = _tracker_body(_li(2, "2", title="B"))
        for jid in ("1", "2", "4", "5"):
            self.conn.execute("INSERT INTO dismissed VALUES(?,?)",
                              (f"{LI}{jid}", "2026-11-15T10:00:00"))
        reposts.remember(self.conn, _li(4, "4", title="D"), "2026-11-15")
        self.conn.commit()

        self.assertEqual(reposts.backfill(self.conn, old, now), (1, 0))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM dismissed_job").fetchone()[0], 1)   # dry run
        self.assertEqual(reposts.backfill(self.conn, old, now, True), (1, 1))
        self.assertEqual(reposts.backfill(self.conn, old, now, True), (0, 0))
        got = dict(self.conn.execute("SELECT title, at FROM dismissed_job"))
        # The window runs from the day it was deleted, not from the backfill.
        self.assertEqual(got, {"A": "2026-11-15T10:00:00", "D": "2026-11-15"})

    # ---- not downloading mail already read ---------------------------------
    class _M:
        def __init__(self, reply=None, typ="OK", boom=False):
            self.reply, self.typ, self.boom, self.asked = reply, typ, boom, []

        def fetch(self, ids, what):
            self.asked.append((ids, what))
            if self.boom:
                raise OSError("connection reset")
            return self.typ, self.reply

    @staticmethod
    def _hdr(seq, mid):
        head = f"Message-ID: {mid}\r\n\r\n".encode() if mid else b"\r\n"
        return (f"{seq} (BODY[HEADER.FIELDS (MESSAGE-ID)] {{{len(head)}}}"
                .encode(), head)

    def test_a_message_already_read_is_found_from_its_header_alone(self):
        ib = _mod("ib_reposts", "inbox.py")
        M = self._M([self._hdr(1, "<a@x>"), b")", self._hdr(2, "<b@x>"), b")",
                     self._hdr(3, None), b")"])
        # Message 3 has no Message-ID. Neither its number nor the word "None"
        # in the seen list may be taken for it.
        got = ib.already_read(M, [b"1", b"2", b"3"], {"<a@x>", "3", "None"})
        self.assertEqual(got, {b"1"})
        # One command for the whole window, and headers only.
        self.assertEqual(M.asked, [(b"1,2,3", ib.MSGID_PEEK)])
        self.assertIn("HEADER.FIELDS (MESSAGE-ID)", ib.MSGID_PEEK)
        self.assertNotIn("RFC822", ib.MSGID_PEEK)

    def test_anything_unclear_is_downloaded_as_before(self):
        ib = _mod("ib_reposts2", "inbox.py")
        seen = {"<a@x>"}
        for name, M in (
                ("command fails", self._M(boom=True)),
                ("server says NO", self._M([self._hdr(1, "<a@x>")], typ="NO")),
                ("empty reply", self._M([])),
                ("reply is None", self._M(None)),
                ("no tuples", self._M([b")", b"junk"])),
                ("unparseable prefix", self._M([(b"* garbage", b"Message-ID: "
                                                 b"<a@x>\r\n\r\n")])),
                ("an id we did not ask for", self._M([self._hdr(9, "<a@x>")]))):
            with self.subTest(name):
                self.assertEqual(ib.already_read(M, [b"1"], seen), set())
        # Nothing to compare against: no command is sent at all.
        M = self._M([self._hdr(1, "<a@x>")])
        self.assertEqual(ib.already_read(M, [b"1"], set()), set())
        self.assertEqual(ib.already_read(M, [], seen), set())
        self.assertEqual(M.asked, [])


class TestMailRunHoldsRepostsBack(unittest.TestCase):
    """inbox.main() end to end, against a fake mailbox. No network.

    What must hold: a repost is LISTED and flagged, and is neither pushed nor
    added; a genuinely new job still is both; and a message read on an earlier
    night is never downloaded again.
    """

    BLOB = ("DevOps Engineer Kubernetes Terraform AWS CI/CD Docker Linux "
            "Python Ansible Jenkins Prometheus Helm GitLab")

    def setUp(self):
        self.ib = _mod("ib_run", "inbox.py")
        self.tmp = tempfile.mkdtemp()
        self.tracker = os.path.join(self.tmp, "applications.md")
        self.dbp = os.path.join(self.tmp, "seen.sqlite3")
        self.pushed, self.bodies = [], []

    def _job(self, jid, company="Acme Corp", title="DevOps Engineer",
             location="Toronto, ON"):
        return {"url": f"{LI}{jid}", "title": title, "company": company,
                "location": location, "blob": self.BLOB}

    def _run(self, mail, tracker=(), seen_mids=(), deleted=(), argv=()):
        """mail: {seq: (message-id, [jobs])}. Returns the printed digest."""
        test, ib = self, self.ib
        with open(self.tracker, "w") as fh:
            fh.write(_tracker_body(*tracker))

        class FakeIMAP:
            def __init__(self, host): pass
            def login(self, u, p): pass
            def select(self, folder, readonly=False): pass
            def logout(self): pass

            def search(self, _, crit):
                return "OK", [" ".join(str(k) for k in mail).encode()]

            def fetch(self, ids, what):
                if what == ib.MSGID_PEEK:
                    out = []
                    for k in ids.split(b","):
                        out += [TestLinkedInReposts._hdr(
                            int(k), mail[int(k)][0]), b")"]
                    return "OK", out
                test.bodies.append(int(ids))
                mid = mail[int(ids)][0]
                return "OK", [(b"x", f"Message-ID: {mid}\r\nSubject: s\r\n\r\n"
                               f"{int(ids)}".encode())]

        def extract(msg):
            seq = int(msg.get_content().strip())
            return "linkedin.com", "alert", [dict(j) for j in mail[seq][1]]

        class NoLock:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def notify(jobs, topic):
            test.pushed += [j["url"] for j in jobs]
            return len(jobs)

        P = unittest.mock.patch.object
        out = io.StringIO()
        with P(jr, "DB", self.dbp), P(jr, "TRACKER", self.tracker), \
                P(jr, "FileLock", NoLock), P(jr, "notify", notify), \
                P(jr, "ntfy_topic", lambda: "t"), \
                P(ib.imaplib, "IMAP4_SSL", FakeIMAP), \
                P(ib, "extract", extract), \
                P(ib, "load_config", lambda: {"host": "h", "user": "u",
                                              "password": "p"}), \
                P(sys, "argv", ["inbox.py", "--notify", "--track", *argv]), \
                contextlib.redirect_stdout(out):
            c = jr.db()
            ib.db().close()
            for m in seen_mids:
                c.execute("INSERT INTO mail_seen VALUES(?,?)", (m, "x"))
            for row, at in deleted:
                reposts.remember(c, row, at)
            c.commit(); c.close()
            self.assertEqual(ib.main(), 0)
        return out.getvalue()

    def _tracked_urls(self):
        with open(self.tracker) as fh:
            return sorted(r["url"] for r in jr.parse_tracker_rows(fh.read()))

    def test_a_new_job_is_pushed_and_added(self):
        out = self._run({1: ("<m1@x>", [self._job("900")])})
        self.assertEqual(self.pushed, [f"{LI}900"])
        self.assertEqual(self._tracked_urls(), [f"{LI}900"])
        self.assertNotIn("repost", out)

    def test_a_new_number_for_a_tracked_job_is_listed_not_pushed(self):
        today = datetime.now(timezone.utc).date().isoformat()
        out = self._run({1: ("<m1@x>", [self._job("900"),
                                        self._job("901", title="SRE")])},
                        tracker=[_li(7, "111", found=today)])
        self.assertEqual(self.pushed, [f"{LI}901"])
        self.assertEqual(self._tracked_urls(), [f"{LI}111", f"{LI}901"])
        # Never dropped from the digest, and the reason is on the row.
        self.assertIn(f"{LI}900", out)
        self.assertIn("repost of row #7 in your tracker", out)
        self.assertIn("1 repost(s) of jobs you already have", out)

    def test_a_new_number_for_a_deleted_job_is_listed_not_pushed(self):
        at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        out = self._run({1: ("<m1@x>", [self._job("900")])},
                        deleted=[(_li(0, "111"), at)])
        self.assertEqual(self.pushed, [])
        self.assertEqual(self._tracked_urls(), [])
        self.assertIn(f"{LI}900", out)
        self.assertIn(f"repost of a job you deleted on {at[:10]}", out)

    def test_a_deleted_job_comes_back_after_the_window(self):
        old = (datetime.now() - timedelta(days=61)).strftime("%Y-%m-%dT%H:%M:%S")
        self._run({1: ("<m1@x>", [self._job("900")])},
                  deleted=[(_li(0, "111"), old)])
        self.assertEqual(self.pushed, [f"{LI}900"])
        self.assertEqual(self._tracked_urls(), [f"{LI}900"])

    def test_a_tracked_job_lets_go_after_the_window(self):
        old = (datetime.now() - timedelta(days=61)).date().isoformat()
        self._run({1: ("<m1@x>", [self._job("900")])},
                  tracker=[_li(7, "111", found=old)])
        self.assertEqual(self.pushed, [f"{LI}900"])
        self.assertEqual(self._tracked_urls(), [f"{LI}111", f"{LI}900"])

    def test_a_copy_that_would_not_be_pushed_cannot_hold_its_twin_back(self):
        """900 has been in the mail for ten days, so it is listed and not
        pushed. 901 is the same job under a new number, and nothing has it:
        no tracker row, no deletion. Merging 901 into 900 would leave the job
        pushed by neither."""
        ten = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(
            timespec="seconds")
        c = sqlite3.connect(self.dbp)
        c.execute("CREATE TABLE IF NOT EXISTS mail_role("
                  "url TEXT PRIMARY KEY, first_seen TEXT, title TEXT)")
        c.execute("INSERT INTO mail_role VALUES(?,?,?)",
                  (f"{LI}900", ten, "DevOps Engineer"))
        c.commit(); c.close()
        out = self._run({1: ("<m1@x>", [self._job("900")]),
                         2: ("<m2@x>", [self._job("901")])})
        self.assertEqual(self.pushed, [f"{LI}901"])
        self.assertIn("first mailed to you 10 days ago", out)

    def test_repost_days_is_honoured(self):
        at = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S")
        self._run({1: ("<m1@x>", [self._job("900")])},
                  deleted=[(_li(0, "111"), at)], argv=["--repost-days", "3"])
        self.assertEqual(self.pushed, [f"{LI}900"])

    def test_two_numbers_for_one_job_in_one_run_are_pushed_once(self):
        out = self._run({1: ("<m1@x>", [self._job("900")]),
                         2: ("<m2@x>", [self._job("901"),
                                        self._job("902", location="Calgary, AB")])})
        self.assertEqual(len(self.pushed), 2)
        self.assertEqual(len({u for u in self.pushed}
                             & {f"{LI}900", f"{LI}901"}), 1)
        self.assertIn(f"{LI}902", self.pushed)
        self.assertEqual(len(self._tracked_urls()), 2)
        # Both copies are still in the digest.
        self.assertIn(f"{LI}900", out)
        self.assertIn(f"{LI}901", out)
        self.assertIn("in this mail — pushed and added once", out)

    def test_a_job_with_no_employer_is_never_held_back(self):
        today = datetime.now(timezone.utc).date().isoformat()
        self._run({1: ("<m1@x>", [self._job("900", company=None),
                                  self._job("901", company=None)])},
                  tracker=[_li(7, "111", company="Linkedin.com", found=today)])
        self.assertEqual(sorted(self.pushed), [f"{LI}900", f"{LI}901"])

    def test_a_message_read_before_is_not_downloaded_again(self):
        mail = {1: ("<old@x>", [self._job("900")]),
                2: ("<new@x>", [self._job("901", title="SRE")])}
        self._run(mail, seen_mids=["<old@x>"])
        self.assertEqual(self.bodies, [2])
        self.assertEqual(self.pushed, [f"{LI}901"])

    def test_all_downloads_everything(self):
        mail = {1: ("<old@x>", [self._job("900")])}
        self._run(mail, seen_mids=["<old@x>"], argv=["--all"])
        self.assertEqual(self.bodies, [1])

    def test_the_cron_line_and_the_table_are_wired(self):
        self.assertEqual(self.ib.reposts.DAYS, 60)
        c = sqlite3.connect(":memory:")
        c.execute(jr.DISMISSED_JOB_DDL)
        cols = [r[1] for r in c.execute("PRAGMA table_info(dismissed_job)")]
        self.assertEqual(cols, ["url", "company", "title", "location",
                                "source", "at"])


class _Wire:
    """A fake urllib.request.urlopen: a list of scripted answers, and a record
    of every request that was actually sent."""

    class _Resp:
        def __init__(self, body, headers):
            self._b, self.headers = body, _Hdrs(headers)

        def read(self): return self._b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    def __call__(self, r, timeout=None):
        self.sent.append(r)
        kind, a, b = self.answers.pop(0) if len(self.answers) > 1 \
            else self.answers[0]
        if kind == "ok":
            return self._Resp(json.dumps(a).encode(), b or {})
        if kind == "raw":
            return self._Resp(a, b or {})
        raise urllib.error.HTTPError(r.full_url, a, "nope", _Hdrs(b or {}),
                                     None)

    def header(self, i, name):
        return dict((k.lower(), v) for k, v in self.sent[i].header_items()
                    ).get(name.lower())


def ok(data=None, **headers):
    return ("ok", {} if data is None else data, headers)


def err(code, **headers):
    return ("err", code, {k.replace("_", "-"): v for k, v in headers.items()})


class _FetchCase(unittest.TestCase):
    """A private fetchcore, a fake wire, and a clock that can be moved."""

    def setUp(self):
        self.fc = _mod(f"fc_{type(self).__name__}_{self._testMethodName}",
                       "fetchcore.py")
        self.tmp = tempfile.mkdtemp()
        self.now = [1_800_000_000.0]
        p = unittest.mock.patch
        self._patches = [
            p.object(time, "sleep", lambda *_: None),
            p.object(time, "time", lambda: self.now[0])]
        for x in self._patches:
            x.start()
            self.addCleanup(x.stop)

    def wire(self, *answers):
        w = _Wire(*answers)
        x = unittest.mock.patch.object(urllib.request, "urlopen", w)
        x.start()
        self.addCleanup(x.stop)
        return w


G = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=false"
G2 = "https://boards-api.greenhouse.io/v1/boards/other/jobs?content=false"
LV = "https://api.lever.co/v0/postings/acme?mode=json"


class TestBackingOffWhenAskedToSlowDown(_FetchCase):
    """A real 429 closes the HOST, for as long as it asked.

    Until 2026-12-21 the request that was refused was not sent again, and
    every other request to the same host was - the rest of the burst, and the
    whole burst again five minutes later.
    """

    def test_one_429_stops_every_later_request_to_that_host(self):
        w = self.wire(err(429), ok())
        with self.assertRaises(urllib.error.HTTPError):
            self.fc.req(G)
        with self.assertRaises(self.fc.BackingOff) as cm:
            self.fc.req(G2)
        self.assertEqual(len(w.sent), 1, "the second request must not be sent")
        self.assertEqual(cm.exception.host, "boards-api.greenhouse.io")
        with self.assertRaises(self.fc.BackingOff):
            self.fc.get_text(G2)
        self.assertEqual(len(w.sent), 1)
        # Another host is none of its business.
        self.assertEqual(self.fc.req(LV), {})
        self.assertEqual(len(w.sent), 2)

    def test_get_text_starts_a_wait_too(self):
        w = self.wire(err(429))
        with self.assertRaises(urllib.error.HTTPError):
            self.fc.get_text(G)
        with self.assertRaises(self.fc.BackingOff):
            self.fc.req(G2)
        self.assertEqual(len(w.sent), 1)

    def test_the_wait_is_what_the_server_asked_for(self):
        for headers, want, why in (
                ({"Retry_After": "600"}, 600, "Retry-After 600s"),
                ({"Retry_After": "5"}, self.fc.BACKOFF_FLOOR, "Retry-After 5s"),
                ({"Retry_After": "999999"}, self.fc.BACKOFF_MAX, "Retry-After"),
                ({}, self.fc.BACKOFF_FIRST, "no Retry-After"),
                ({"Retry_After": "soon"}, self.fc.BACKOFF_FIRST,
                 "no Retry-After")):
            with self.subTest(headers=headers):
                self.fc.forget_backoff()
                self.wire(err(429, **headers))
                with self.assertRaises(urllib.error.HTTPError):
                    self.fc.req(G)
                (e,) = self.fc.backing_off().values()
                self.assertEqual(e["until"] - self.now[0], want)
                self.assertIn(why, e["why"])

    def test_retry_after_reads_both_spellings(self):
        f, now = self.fc.retry_after, self.now[0]
        self.assertEqual(f({"Retry-After": "120"}), 120)
        self.assertEqual(f({"Retry-After": " 7 "}), 7)
        stamp = time.strftime("%a, %d %b %Y %H:%M:%S GMT",
                              time.gmtime(now + 300))
        self.assertEqual(f({"Retry-After": stamp}), 300)
        past = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(now - 9))
        self.assertEqual(f({"Retry-After": past}), 0)
        for none in ({}, {"Retry-After": ""}, {"Retry-After": "soon"},
                     {"Retry-After": "-5"}, None):
            self.assertIsNone(f(none))

    def test_a_bot_challenge_is_not_a_request_for_quiet(self):
        """Workday's challenge arrives as a 429 and waiting does not clear it.
        Backing off would blind 59 tenants that are read between waves."""
        w = self.wire(err(429, cf_mitigated="challenge"))
        for call in (self.fc.req, self.fc.get_text):
            with self.assertRaises(urllib.error.HTTPError):
                call(G)
        self.assertEqual(self.fc.backing_off(), {})
        self.assertEqual(len(w.sent), 2)

    def test_other_errors_do_not_start_a_wait(self):
        for code in (403, 404, 500, 503):
            self.wire(err(code))
            with self.assertRaises(urllib.error.HTTPError):
                self.fc.req(G)
            self.assertEqual(self.fc.backing_off(), {}, code)

    def test_the_rest_of_a_burst_does_not_lengthen_the_wait(self):
        """24 workers are mid-burst when the first 429 lands, and each of
        their requests is refused too. One request for quiet, not 24."""
        self.wire(err(429))
        with self.assertRaises(urllib.error.HTTPError):
            self.fc.req(G)
        first = self.fc.backing_off()
        self.now[0] += 2
        self.fc._refused(G2, urllib.error.HTTPError(G2, 429, "x", _Hdrs({}),
                                                    None))
        self.assertEqual(self.fc.backing_off(), first)

    def test_the_first_answer_after_the_wait_ends_it(self):
        w = self.wire(err(429), ok({"jobs": [1]}), ok())
        with self.assertRaises(urllib.error.HTTPError):
            self.fc.req(G)
        self.now[0] += self.fc.BACKOFF_FIRST - 1
        with self.assertRaises(self.fc.BackingOff):
            self.fc.req(G)
        self.now[0] += 2
        self.assertEqual(self.fc.req(G), {"jobs": [1]})
        self.assertEqual(self.fc.backing_off(), {})
        self.assertEqual(self.fc._BO, {})
        self.assertEqual(len(w.sent), 2)

    def test_refused_again_straight_after_a_wait_doubles_it(self):
        self.wire(err(429))
        waits = []
        for _ in range(7):
            with self.assertRaises(urllib.error.HTTPError):
                self.fc.req(G)
            (e,) = self.fc.backing_off().values()
            waits.append(int(e["until"] - self.now[0]))
            self.now[0] = e["until"] + 1
        first = self.fc.BACKOFF_FIRST
        self.assertEqual(waits, [first, first * 2, first * 4, first * 8,
                                 first * 16, self.fc.BACKOFF_MAX,
                                 self.fc.BACKOFF_MAX])

    def test_a_wait_that_ended_long_ago_is_not_a_repeat(self):
        self.wire(err(429))
        with self.assertRaises(urllib.error.HTTPError):
            self.fc.req(G)
        self.now[0] += self.fc.BACKOFF_FIRST + self.fc.BACKOFF_MAX + 5
        with self.assertRaises(urllib.error.HTTPError):
            self.fc.req(G)
        (e,) = self.fc.backing_off().values()
        self.assertEqual((e["step"], e["until"] - self.now[0]),
                         (1, self.fc.BACKOFF_FIRST))

    def test_the_message_is_not_counted_as_a_refusal(self):
        """ratecheck counts 429 lines. A request that was never sent is not
        one, and must not read like one."""
        rc = _mod("rc_bo", "ratecheck.py")
        msg = str(self.fc.BackingOff("api.lever.co", self.now[0] + 60,
                                     "HTTP 429, Retry-After 60s"))
        line = f"- lever/acme: BackingOff {msg}"
        self.assertIn("api.lever.co", msg)
        self.assertNotRegex(line, rc.HTTP_429)

    # ---- shared between lanes ---------------------------------------------
    def test_nothing_is_written_unless_a_file_is_named(self):
        self.wire(err(429))
        keep = os.getcwd()
        os.chdir(self.tmp)
        try:
            with self.assertRaises(urllib.error.HTTPError):
                self.fc.req(G)
        finally:
            os.chdir(keep)
        self.assertEqual(os.listdir(self.tmp), [])
        self.assertIsNone(self.fc._BO_FILE[0])

    def test_one_lane_honours_a_wait_another_lane_was_given(self):
        path = os.path.join(self.tmp, ".backoff.json")
        self.fc.share_backoff(path)
        self.wire(err(429, Retry_After="900"))
        with self.assertRaises(urllib.error.HTTPError):
            self.fc.req(G)
        other = _mod("fc_other_lane", "fetchcore.py")
        other.share_backoff(path)
        w = self.wire(ok())
        with self.assertRaises(other.BackingOff):
            other.req(G2)
        self.assertEqual(w.sent, [])
        # ...and the first answer after the wait takes it out of the file.
        self.now[0] += 901
        self.assertEqual(other.req(G2), {})
        with open(path) as fh:
            self.assertEqual(json.load(fh), {})
        self.assertEqual(os.listdir(self.tmp), [".backoff.json"])

    def test_two_lanes_writing_about_two_hosts_keep_both(self):
        path = os.path.join(self.tmp, ".backoff.json")
        a, b = self.fc, _mod("fc_lane_b", "fetchcore.py")
        a.share_backoff(path)
        b.share_backoff(path)
        self.wire(err(429))
        with self.assertRaises(urllib.error.HTTPError):
            a.req(G)
        with self.assertRaises(urllib.error.HTTPError):
            b.req(LV)
        with open(path) as fh:
            self.assertEqual(sorted(json.load(fh)),
                             ["api.lever.co", "boards-api.greenhouse.io"])

    def test_a_damaged_file_blinds_nothing(self):
        path = os.path.join(self.tmp, ".backoff.json")
        for text in ("{not json", "[]", '"x"', ""):
            with open(path, "w") as fh:
                fh.write(text)
            self.fc.forget_backoff()
            self.fc.share_backoff(path)
            self.assertEqual(self.fc.backing_off(), {}, text)
        with open(path, "w") as fh:
            json.dump({"bad.example": {"until": "tomorrow"},
                       "worse.example": 7,
                       "good.example": {"until": self.now[0] + 60, "step": 1,
                                        "why": "w"}}, fh)
        self.fc.share_backoff(path)
        self.assertEqual(list(self.fc.backing_off()), ["good.example"])
        self.fc.share_backoff(os.path.join(self.tmp, "missing.json"))


class TestConditionalRequests(_FetchCase):
    """An unchanged board is not downloaded again.

    Measured 2026-12-21: Greenhouse, Lever and SmartRecruiters each send an
    ETag and each answer 304 with no body when it is sent back - against
    293 kB for one Lever board, every five minutes.
    """

    BODY = {"jobs": [{"id": 1, "title": "DevOps Engineer"}]}

    def cache(self):
        d = os.path.join(self.tmp, "cache")
        self.fc.use_cache(d)
        return d

    def test_it_is_off_unless_a_directory_is_named(self):
        w = self.wire(ok(self.BODY, ETag='W/"a"'))
        self.assertEqual(self.fc.req(G, cond=True), self.BODY)
        self.assertEqual(self.fc.req(G, cond=True), self.BODY)
        self.assertIsNone(w.header(1, "If-None-Match"))
        self.assertEqual(os.listdir(self.tmp), [])
        self.assertEqual(self.fc.COND, {})

    def test_the_second_read_is_conditional_and_a_304_returns_the_copy(self):
        self.cache()
        w = self.wire(ok(self.BODY, ETag='W/"a"'), err(304))
        self.assertEqual(self.fc.req(G, cond=True), self.BODY)
        self.assertIsNone(w.header(0, "If-None-Match"))
        self.assertEqual(self.fc.req(G, cond=True), self.BODY)
        self.assertEqual(w.header(1, "If-None-Match"), 'W/"a"')
        self.assertEqual(len(w.sent), 2)
        host = "boards-api.greenhouse.io"
        self.assertEqual(dict(self.fc.COND), {(host, "downloaded"): 1,
                                              (host, "unchanged"): 1})

    def test_a_changed_board_replaces_the_copy(self):
        self.cache()
        new = {"jobs": []}
        w = self.wire(ok(self.BODY, ETag='W/"a"'), ok(new, ETag='W/"b"'),
                      err(304))
        self.fc.req(G, cond=True)
        self.assertEqual(self.fc.req(G, cond=True), new)
        self.assertEqual(self.fc.req(G, cond=True), new)
        self.assertEqual(w.header(2, "If-None-Match"), 'W/"b"')

    def test_only_a_request_that_asks_is_conditional(self):
        self.cache()
        w = self.wire(ok(self.BODY, ETag='W/"a"'))
        self.fc.req(G, cond=True)
        self.fc.req(G)                              # a plain read
        self.fc.req(G, {"q": 1}, cond=True)         # a POST
        self.fc.req(G2, cond=True)                  # another URL
        for i in (1, 2, 3):
            self.assertIsNone(w.header(i, "If-None-Match"), i)

    def test_no_etag_means_nothing_is_kept(self):
        d = self.cache()
        w = self.wire(ok(self.BODY))
        self.fc.req(G, cond=True)
        self.fc.req(G, cond=True)
        self.assertEqual(os.listdir(d), [])
        self.assertIsNone(w.header(1, "If-None-Match"))

    def test_every_board_is_downloaded_whole_at_least_every_six_hours(self):
        """Whatever the server says about it. A cache that could answer 304
        for ever would be a way to stop seeing a board without noticing."""
        self.cache()
        w = self.wire(ok(self.BODY, ETag='W/"a"'))
        self.fc.req(G, cond=True)
        self.now[0] += self.fc.CACHE_MAX_AGE - 1
        self.fc.req(G, cond=True)
        self.assertEqual(w.header(1, "If-None-Match"), 'W/"a"')
        self.now[0] += self.fc.CACHE_MAX_AGE + 2
        self.fc.req(G, cond=True)
        self.assertIsNone(w.header(2, "If-None-Match"))
        self.assertEqual(self.fc.CACHE_MAX_AGE, 6 * 3600)

    def _damage(self, d, **change):
        (name,) = os.listdir(d)
        path = os.path.join(d, name)
        with gzip.open(path, "rt") as fh:
            e = json.load(fh)
        e.update(change)
        with gzip.open(path, "wt") as fh:
            json.dump(e, fh)
        return path

    def test_a_304_for_a_copy_that_will_not_parse_is_asked_again_plainly(self):
        d = self.cache()
        w = self.wire(ok(self.BODY, ETag='W/"a"'), err(304),
                      ok(self.BODY, ETag='W/"a"'))
        self.fc.req(G, cond=True)
        path = self._damage(d, body="{truncated")
        self.assertEqual(self.fc.req(G, cond=True), self.BODY)
        self.assertEqual(len(w.sent), 3)
        self.assertEqual(w.header(1, "If-None-Match"), 'W/"a"')
        self.assertIsNone(w.header(2, "If-None-Match"))
        self.assertFalse(os.path.exists(path))

    def test_a_copy_that_cannot_be_trusted_is_not_offered(self):
        for change in ({"url": G2}, {"etag": ""}, {"body": None},
                       {"at": "yesterday"}):
            with self.subTest(change=change):
                d = os.path.join(self.tmp, f"c{len(os.listdir(self.tmp))}")
                self.fc.use_cache(d)
                w = self.wire(ok(self.BODY, ETag='W/"a"'))
                self.fc.req(G, cond=True)
                self._damage(d, **change)
                self.fc.req(G, cond=True)
                self.assertIsNone(w.header(1, "If-None-Match"))
        # Not gzip at all.
        d = self.cache()
        w = self.wire(ok(self.BODY, ETag='W/"a"'))
        self.fc.req(G, cond=True)
        (name,) = os.listdir(d)
        with open(os.path.join(d, name), "wb") as fh:
            fh.write(b"not gzip")
        self.assertEqual(self.fc.req(G, cond=True), self.BODY)
        self.assertIsNone(w.header(1, "If-None-Match"))

    def test_a_304_ends_a_wait_like_any_other_answer(self):
        self.cache()
        self.wire(ok(self.BODY, ETag='W/"a"'), err(429), err(304))
        self.fc.req(G, cond=True)
        with self.assertRaises(urllib.error.HTTPError):
            self.fc.req(G, cond=True)
        self.now[0] += self.fc.BACKOFF_FIRST + 1
        self.assertEqual(self.fc.req(G, cond=True), self.BODY)
        self.assertEqual(self.fc._BO, {})

    def test_copies_of_boards_no_longer_polled_are_pruned(self):
        d = self.cache()
        self.wire(ok(self.BODY, ETag='W/"a"'))
        self.fc.req(G, cond=True)
        self.fc.req(G2, cond=True)
        old = os.path.join(d, sorted(os.listdir(d))[0])
        stale = self.now[0] - 8 * 86400
        os.utime(old, (stale, stale))
        for p in os.listdir(d):
            if os.path.join(d, p) != old:
                os.utime(os.path.join(d, p), (self.now[0], self.now[0]))
        self.assertEqual(self.fc.prune_cache(), 1)
        self.assertEqual(len(os.listdir(d)), 1)
        self.assertFalse(os.path.exists(old))
        self.assertEqual(self.fc.prune_cache(), 0)

    def test_the_three_adapters_ask_conditionally_for_the_listing_only(self):
        seen = []

        def req(url, cond=False):
            seen.append((url.split("/")[2], cond))
            return {"content": [], "jobs": []} if "lever" not in url else []
        G_, L_, S_ = adapters.greenhouse, adapters.lever, adapters.smartrecruiters
        keep = (G_.req, L_.req, S_.req)
        G_.req = L_.req = S_.req = req
        try:
            G_.fetch_greenhouse("acme")
            L_.fetch_lever("acme")
            S_.fetch_smartrecruiters("acme")
            j = {"blob": ""}
            G_.hydrate(j, ("greenhouse", "acme", 1))
        finally:
            G_.req, L_.req, S_.req = keep
        self.assertEqual(seen, [("boards-api.greenhouse.io", True),
                                ("api.lever.co", True),
                                ("api.smartrecruiters.com", True),
                                ("boards-api.greenhouse.io", False)])


class TestTheSweepSaysWhatTheHostsToldIt(unittest.TestCase):
    """Back-off and unchanged boards in the digest footer. No network."""

    def sweep(self, fetch, boards=("A", "B", "C")):
        d = tempfile.mkdtemp()
        tpath = os.path.join(d, "targets.json")
        with open(tpath, "w") as fh:
            json.dump({"fake": list(boards), "devops_vendors": []}, fh)
        keep = (jr.DB, jr.TARGETS, sys.argv)
        adapters.ADAPTERS["fake"] = fetch
        try:
            jr.DB, jr.TARGETS = os.path.join(d, "t.sqlite3"), tpath
            sys.argv = ["job_radar.py", "--targets", tpath, "--min-score", "0"]
            with contextlib.redirect_stdout(io.StringIO()) as buf, \
                    contextlib.redirect_stderr(io.StringIO()):
                jr.main()
        finally:
            adapters.ADAPTERS.pop("fake", None)
            jr.DB, jr.TARGETS, sys.argv = keep
        return buf.getvalue()

    def setUp(self):
        fc.forget_backoff()
        fc.COND.clear()
        self.addCleanup(fc.forget_backoff)
        self.addCleanup(fc.COND.clear)

    def test_boards_not_asked_are_one_line_not_one_error_each(self):
        until = time.time() + 600

        def fetch(tok):
            if tok == "A":
                raise urllib.error.HTTPError("u", 429, "Too Many Requests",
                                             _Hdrs({}), None)
            raise fc.BackingOff("api.fake.example", until, "HTTP 429, "
                                "Retry-After 600s")
        with unittest.mock.patch.object(
                fc, "backing_off", lambda now=None: {"api.fake.example": {
                    "until": until, "step": 1,
                    "why": "HTTP 429, Retry-After 600s"}}):
            out = self.sweep(fetch)
        self.assertIn("Asked to slow down", out)
        self.assertIn("- api.fake.example: 2 boards not read this run, "
                      "asking again after "
                      + time.strftime("%H:%M", time.localtime(until))
                      + " (HTTP 429, Retry-After 600s)", out)
        self.assertNotIn("BackingOff", out)
        # The board that took the 429 is named, and not as a dead board.
        self.assertIn("Refused with HTTP 429", out)
        self.assertIn("- fake/A: HTTPError HTTP Error 429", out)
        self.assertNotIn("Dead boards", out)

    def test_a_quiet_run_says_nothing_about_any_of_it(self):
        out = self.sweep(lambda tok: [])
        for words in ("Asked to slow down", "Refused with HTTP 429",
                      "Unchanged since the last read"):
            self.assertNotIn(words, out)

    def test_slow_down_lines(self):
        self.assertEqual(jr.slow_down_lines({}, {}), [])
        at = time.mktime((2026, 12, 21, 14, 35, 0, 0, 0, -1))
        got = jr.slow_down_lines(
            {"a.example": {"until": at, "step": 3, "why": "HTTP 429, no "
                           "Retry-After"},
             "b.example": {"until": at, "step": 1, "why": ""}},
            {"a.example": 201, "c.example": 4})
        self.assertIn("do NOT prune", got[1])
        self.assertEqual(got[2:], [
            "- a.example: 201 boards not read this run, asking again after "
            "14:35 (HTTP 429, no Retry-After), refused 3 times running",
            # A wait that began on this run's last request skipped nothing
            # yet, and is still said.
            "- b.example: 0 boards not read this run, asking again after "
            "14:35",
            "- c.example: 4 boards not read this run, asking again after "
            "the wait has just ended"])

    def test_unchanged_lines(self):
        self.assertEqual(jr.unchanged_lines({}), [])
        import collections
        c = collections.Counter({("g.example", "unchanged"): 180,
                                 ("g.example", "downloaded"): 21,
                                 ("l.example", "downloaded"): 5})
        got = jr.unchanged_lines(c)
        self.assertEqual(got[1], "**Unchanged since the last read, so not "
                         "downloaded again:** g.example 180 of 201 · "
                         "l.example 0 of 5")

    def test_the_sweep_reports_the_conditional_requests(self):
        fc.COND["g.example", "unchanged"] += 2
        fc.COND["g.example", "downloaded"] += 1
        self.assertIn("g.example 2 of 3", self.sweep(lambda tok: []))

    def test_only_the_command_line_shares_state_with_the_real_lanes(self):
        """main() is driven by tests with fake adapters. If it named the real
        files, a faked 429 would close a real host for the real lanes."""
        with open(os.path.join(HERE, "job_radar.py")) as fh:
            src = fh.read()
        body, tail = src.split('\nif __name__ == "__main__":\n')
        self.assertIn("share_http_state()", tail)
        self.assertEqual(body.count("share_http_state()"), 1)   # its def
        self.assertNotIn("share_backoff(", body.split("def share_http_state")[0])
        self.assertNotIn("use_cache(", body.split("def share_http_state")[0])
        with open(os.path.join(HERE, "board_health.py")) as fh:
            bh = fh.read()
        body, tail = bh.split('\nif __name__ == "__main__":\n')
        self.assertIn("fetchcore.share_backoff(jr.BACKOFF_FILE)", tail)
        self.assertNotIn("share_backoff", body)
        self.assertEqual(os.path.dirname(jr.BACKOFF_FILE), HERE)
        self.assertEqual(os.path.dirname(jr.HTTP_CACHE), HERE)
        # The sweep that just ran named neither.
        self.assertEqual(fc.shared_state(), (None, None))

    def test_share_http_state_names_both_and_prunes(self):
        d = tempfile.mkdtemp()
        calls = []
        P = unittest.mock.patch.object
        with P(jr, "BACKOFF_FILE", os.path.join(d, "b.json")), \
                P(jr, "HTTP_CACHE", os.path.join(d, "cache")), \
                P(fc, "share_backoff", lambda p: calls.append(("bo", p))), \
                P(fc, "use_cache", lambda p: calls.append(("cache", p))), \
                P(fc, "prune_cache", lambda: calls.append(("prune",))):
            jr.share_http_state()
        self.assertEqual(calls, [("bo", os.path.join(d, "b.json")),
                                 ("cache", os.path.join(d, "cache")),
                                 ("prune",)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
