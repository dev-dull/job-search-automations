"""JSON API additions for API clients such as the MCP server (#85).

Pins: GET /jobs filters (gated, since, limit) and that no filter means the old
behaviour; GET /jobs/<id>; GET /jobs/seen dedupes by key across URL variants
and never scores; the write routes answer JSON to API callers but still
redirect the browser; and a second Apply keeps a recorded outcome.

Needs Flask (requirements.txt); skipped when it isn't installed. db.DB_PATH is
assigned before `app` is imported, because importing app runs db.init_db().
"""

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

flask = importlib.util.find_spec("flask")

import db  # noqa: E402

JSON = {"Accept": "application/json"}
BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


def _job(n, *, fit=80, gated=0, desirability=60):
    analysis = {"candidate_score": fit, "desirability_score": desirability,
                "gate_failures": []}
    return db.upsert_job(
        url=f"https://boards.greenhouse.io/acme/jobs/{n}", company="Acme",
        title=f"Role {n}", description="d" * 200,
        ats_platform="greenhouse", posted_at=None, discovered_by="test",
        fit_score=fit, analysis_json=json.dumps(analysis),
        desirability_score=desirability, gated=gated)


def _set_discovered(job_id, when):
    with db.cursor() as conn:
        conn.execute("UPDATE jobs SET discovered_at = ? WHERE id = ?",
                     (when.strftime("%Y-%m-%d %H:%M:%S"), job_id))


@unittest.skipIf(flask is None, "Flask not installed")
class JobsApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.DB_PATH = Path(tempfile.mkdtemp()) / "api-test.db"
        import app as app_module
        cls.client = app_module.app.test_client()

    def setUp(self):
        db.DB_PATH = Path(tempfile.mkdtemp()) / "api-test.db"
        db.init_db()
        from adapters import _posting
        _posting._cooldown_until.clear()
        self.addCleanup(_posting._cooldown_until.clear)

    def _jobs(self, query=""):
        resp = self.client.get("/jobs" + query)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json()

    # -- GET /jobs filters --------------------------------------------------

    def test_no_filters_returns_every_row_best_first(self):
        _job(1, fit=50, desirability=50)
        _job(2, fit=95, desirability=95)
        _job(3, fit=70, desirability=70, gated=1)
        rows = self._jobs()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["title"], "Role 2")

    def test_gated_filter(self):
        _job(1, gated=0)
        _job(2, gated=1)
        self.assertEqual([r["title"] for r in self._jobs("?gated=0")], ["Role 1"])
        self.assertEqual([r["title"] for r in self._jobs("?gated=1")], ["Role 2"])

    def test_since_relative_and_absolute(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        old = _job(1)
        new = _job(2)
        _set_discovered(old, now - timedelta(days=3))
        _set_discovered(new, now - timedelta(hours=2))
        self.assertEqual([r["title"] for r in self._jobs("?since=24h")], ["Role 2"])
        self.assertEqual(len(self._jobs("?since=7d")), 2)
        day = (now - timedelta(days=1)).date().isoformat()
        self.assertEqual([r["title"] for r in self._jobs(f"?since={day}")], ["Role 2"])

    def test_limit_keeps_the_best_rows_not_the_newest(self):
        _job(1, fit=95, desirability=95)   # oldest id, best rank
        _job(2, fit=40, desirability=40)
        _job(3, fit=60, desirability=60)
        self.assertEqual([r["title"] for r in self._jobs("?limit=2")],
                         ["Role 1", "Role 3"])

    def test_filters_combine_with_status(self):
        a = _job(1)
        _job(2, gated=1)
        with db.cursor() as conn:
            conn.execute("UPDATE jobs SET status = 'closed' WHERE id = ?", (a,))
        self.assertEqual(self._jobs("?status=open&gated=0"), [])

    def test_bad_params_are_400(self):
        for q in ("?gated=yes", "?since=tomorrow", "?since=5w", "?limit=0",
                  "?limit=501", "?limit=ten"):
            resp = self.client.get("/jobs" + q)
            self.assertEqual(resp.status_code, 400, q)
            self.assertIn("error", resp.get_json())

    def test_since_edge_cases(self):
        jid = _job(1)
        _set_discovered(jid, datetime(2026, 12, 1, 12, 0, 0))
        # fractional seconds count: 12:00:00.5 is after the row
        self.assertEqual(self._jobs("?since=2026-12-01T12:00:00.5"), [])
        self.assertEqual(len(self._jobs("?since=2026-12-01T12:00:00")), 1)
        self.assertEqual(len(self._jobs("?since=0999-01-01")), 1)
        # converts to before year 1: a 400, not a 500
        resp = self.client.get("/jobs", query_string={"since": "0001-01-01T00:00:00+01:00"})
        self.assertEqual(resp.status_code, 400)

    # -- GET /jobs/<id> -----------------------------------------------------

    def test_get_one_job(self):
        jid = _job(1)
        resp = self.client.get(f"/jobs/{jid}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["id"], jid)
        self.assertIn("rank_score", body)
        self.assertEqual(self.client.get("/jobs/9999").status_code, 404)

    # -- GET /jobs/seen -----------------------------------------------------

    def test_seen_matches_url_variants_by_key(self):
        jid = _job(7)
        for variant in ("https://boards.greenhouse.io/acme/jobs/7",
                        "https://boards.greenhouse.io/acme/jobs/7?utm_source=x",
                        "https://example.com/careers?gh_jid=7"):
            body = self.client.get("/jobs/seen", query_string={"url": variant}).get_json()
            self.assertTrue(body["seen"], variant)
            self.assertEqual(body["id"], jid)
            self.assertEqual(body["dedupe_key"], "gh:7")
            self.assertTrue(body["scored"])

    def test_seen_unknown_and_missing(self):
        body = self.client.get("/jobs/seen", query_string={
            "url": "https://boards.greenhouse.io/acme/jobs/8"}).get_json()
        self.assertFalse(body["seen"])
        self.assertIsNone(body["id"])
        self.assertEqual(self.client.get("/jobs/seen").status_code, 400)

    def test_seen_prefers_the_exact_posting_among_shared_keys(self):
        u1 = "https://jobs.lever.co/acme/1234abcd-1111-2222-3333-444455556666"
        u2 = "https://jobs.lever.co/acme/1234abcd-9999-8888-7777-666655554444"
        mk = lambda u: db.upsert_job(url=u, company="Acme", title="Role", description="d" * 200,
                                     ats_platform="lever", posted_at=None, discovered_by="test",
                                     fit_score=70, analysis_json="{}")
        first = mk(u1)
        # a second retained row under the same truncated key
        with db.cursor() as conn:
            cur = conn.execute(
                "INSERT INTO jobs (url, title, description, ats_platform, status, fit_score, dedupe_key) "
                "VALUES (?, 'Role', 'd', 'lever', 'applied', 70, ?)", (u2, db.get_job(first)["dedupe_key"]))
            second = cur.lastrowid
        for url, want in ((u1, first), (u2, second)):
            body = self.client.get("/jobs/seen", query_string={"url": url}).get_json()
            self.assertEqual(body["id"], want, url)
            self.assertFalse(body["ambiguous"])
        other = "https://jobs.lever.co/acme/1234abcd-0000-0000-0000-000000000000"
        body = self.client.get("/jobs/seen", query_string={"url": other}).get_json()
        self.assertTrue(body["seen"])
        self.assertIsNone(body["id"])

    # -- posting identity under truncated keys (#98) ------------------------

    L1 = "https://jobs.lever.co/acme/1234abcd-1111-2222-3333-444455556666"
    L2 = "https://jobs.lever.co/acme/1234abcd-9999-8888-7777-666655554444"

    def _lever(self, url, **kw):
        return db.upsert_job(url=url, company="Acme", title="Role", description="d" * 200,
                             ats_platform="lever", posted_at=None, discovered_by="test",
                             fit_score=70, analysis_json="{}", **kw)

    def test_a_colliding_posting_is_never_merged_into_another_row(self):
        first = self._lever(self.L1)
        with self.assertRaises(db.KeyConflict):
            self._lever(self.L2)
        self.assertIsNone(db.get_job_by_url(self.L2))
        self.assertEqual(db.get_job_by_url(self.L1)["id"], first)
        # same posting through another URL form still merges
        self.assertEqual(self._lever(self.L1 + "?lever-source=x"), first)

    def test_score_post_refuses_a_key_conflict_before_scoring(self):
        self._lever(self.L1)
        resp = self.client.post("/jobs/score", json={
            "url": self.L2, "title": "Other role", "description": "x" * 300,
            "fit_score": 50, "analysis": {"candidate_score": 50}})
        self.assertEqual(resp.status_code, 409)
        self.assertIn("different posting", resp.get_json()["error"])
        self.assertEqual(len(self._jobs("?status=all")), 1)

    def test_exact_url_wins_among_rows_sharing_a_key(self):
        first = self._lever(self.L1)
        with db.cursor() as conn:  # a second retained row under the same key
            second = conn.execute(
                "INSERT INTO jobs (url, title, description, status, fit_score, dedupe_key) "
                "VALUES (?, 'Role', 'd', 'applied', 60, ?)",
                (self.L2, db.get_job(first)["dedupe_key"])).lastrowid
        self.assertEqual(db.get_job_by_url(self.L2)["id"], second)
        self.assertEqual(db.get_job_by_url(self.L1)["id"], first)
        self.assertEqual(self._lever(self.L2), second)    # the update lands on L2's row

    def _fake_scorer(self, delay=0.0, fail=False):
        import types, time as _t
        calls = []
        def score_job(**kw):
            calls.append(kw["url"])
            self.scored_with = kw
            _t.sleep(delay)
            if fail:
                raise RuntimeError("boom")
            return {"fit": {"candidate_score": 77}, "usage": {}}
        mod = types.ModuleType("anthropic_client")
        mod.score_job = score_job
        old = sys.modules.get("anthropic_client")
        sys.modules["anthropic_client"] = mod
        self.addCleanup(lambda: sys.modules.__setitem__("anthropic_client", old)
                        if old else sys.modules.pop("anthropic_client", None))
        return calls

    def _fake_fetcher(self, listing=None, error=None):
        """Stand in for the ATS: strict submissions read the listing through
        adapters.fetch_posting. Returns the list of URLs fetched."""
        import app as app_module
        fetched = []
        def fetch_posting(url, key):
            fetched.append(url)
            if error is not None:
                raise error
            out = {"url": url, "title": "Listed title", "company": "Acme",
                   "posted_at": "2026-12-01", "location": "Remote",
                   "description": "The listing's own text. " * 20}
            out.update(listing or {})
            return out
        real = app_module.adapters.fetch_posting
        app_module.adapters.fetch_posting = fetch_posting
        self.addCleanup(setattr, app_module.adapters, "fetch_posting", real)
        return fetched

    def test_one_scoring_call_per_posting_at_a_time(self):
        import threading
        calls = self._fake_scorer(delay=0.3)
        body = {"url": "https://boards.greenhouse.io/acme/jobs/60", "title": "T",
                "description": "x" * 300}
        import app as app_module
        results = []
        def post():
            results.append(app_module.app.test_client().post("/jobs/score", json=body))
        t1 = threading.Thread(target=post); t1.start()
        import time as _t; _t.sleep(0.1)
        post()                                   # while the first is still scoring
        t1.join()
        codes = sorted(r.status_code for r in results)
        self.assertEqual(codes, [200, 409])
        busy = [r for r in results if r.status_code == 409][0].get_json()
        self.assertTrue(busy["in_flight"])
        self.assertEqual(len(calls), 1)          # paid once
        again = self.client.post("/jobs/score", json=body).get_json()
        self.assertTrue(again["cached"])         # and the next one is free
        self.assertEqual(len(calls), 1)

    def test_every_url_form_of_a_posting_claims_the_same_identity(self):
        import app as app_module
        a = app_module._scoring_identity("https://boards.greenhouse.io/acme/jobs/7")
        b = app_module._scoring_identity(
            "https://acme.example/careers/1234abcd-1111-2222-3333-444455556666?gh_jid=7")
        self.assertEqual(a, b)
        full = "https://jobs.ashbyhq.com/acme/12345678-90ab-cdef-1234-567890abcdef"
        partial = "https://acme.example/careers?ashby_jid=12345678"
        self.assertEqual(app_module._scoring_identity(full),
                         app_module._scoring_identity(partial))
        # coarse on purpose: postings sharing a truncated key share a claim
        self.assertEqual(app_module._scoring_identity(self.L1),
                         app_module._scoring_identity(self.L2))

    def test_409s_say_whether_this_request_paid(self):
        self._lever(self.L1)
        resp = self.client.post("/jobs/score", json={
            "url": self.L2, "title": "T", "description": "x" * 300})
        self.assertEqual(resp.status_code, 409)
        self.assertIs(resp.get_json()["scored"], False)

    def test_partial_identifier_never_matches_a_stored_posting(self):
        full = "https://jobs.ashbyhq.com/acme/12345678-90ab-cdef-1234-567890abcdef"
        db.upsert_job(url=full, company="Acme", title="Role", description="d" * 200,
                      ats_platform="ashby", posted_at=None, discovered_by="test",
                      fit_score=70, analysis_json="{}")
        partial = "https://jobs.ashbyhq.com/acme?ashby_jid=12345678"
        resp = self.client.post("/jobs/score", json={
            "url": partial, "title": "T", "description": "x" * 300})
        self.assertEqual(resp.status_code, 409)
        self.assertIs(resp.get_json()["scored"], False)

    def test_strict_submissions_need_the_ats_host(self):
        self._fake_scorer()
        fetched = self._fake_fetcher()
        wrapper = "https://evil.example/careers?gh_jid=123"
        resp = self.client.post("/jobs/score", json={"url": wrapper, "strict": True})
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(fetched, [])   # refused before any request to anyone
        self.assertFalse(self.client.get("/jobs/seen", query_string={"url": wrapper}).get_json()["seen"])
        ok = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/acme/jobs/123", "strict": True})
        self.assertEqual(ok.status_code, 200)
        # without strict (the plugin, the poller) wrappers still work as before
        plain = self.client.post("/jobs/score", json={
            "url": "https://acme.example/careers?gh_jid=124", "title": "T",
            "description": "x" * 300})
        self.assertEqual(plain.status_code, 200)

    def test_strict_submissions_need_a_recognised_ats(self):
        calls = self._fake_scorer()
        fetched = self._fake_fetcher()
        for url in ("https://acme.example/careers/platform-engineer",
                    "http://internal.example/admin", "http://localhost:5000/jobs",
                    # recognised, but the job-store can't read them itself
                    "https://www.linkedin.com/jobs/view/4000000001",
                    "https://acme.taleo.net/careersection/2/jobdetail.ftl?job=1&org=ACME&rid=77"):
            resp = self.client.post("/jobs/score", json={"url": url, "strict": True})
            self.assertEqual(resp.status_code, 422, url)
            self.assertIs(resp.get_json()["scored"], False)
        self.assertEqual(calls, [])
        self.assertEqual(fetched, [])
        self.assertEqual(self._jobs("?status=all"), [])

    def test_rank_write_is_pinned_to_the_posting(self):
        jid = _job(1)
        self.assertIsNone(db.update_rank_score(jid, 50.0, status="ranked", dedupe_key="gh:999"))
        self.assertEqual(db.update_rank_score(jid, 50.0, status="ranked", dedupe_key="gh:1"),
                         "ranked")

    def test_platform_comes_from_the_key_when_not_sent(self):
        self._fake_scorer()
        self._fake_fetcher()
        resp = self.client.post("/jobs/score", json={
            "url": "https://jobs.lever.co/acme/1234abcd-1111-2222-3333-444455556666",
            "strict": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(db.get_job(resp.get_json()["id"])["ats_platform"], "lever")

    def test_rerank_is_pinned_to_the_snapshot(self):
        jid = _job(1)
        rows = db.all_jobs_for_rerank()
        self.assertEqual(rows[0]["dedupe_key"], "gh:1")
        self.assertEqual(self.client.post("/admin/rerank").status_code, 302)

    def test_identifier_source_follows_the_platform(self):
        from urls import posting_uuid, same_posting
        u_a = "1234abcd-1111-2222-3333-444455556666"
        u_b = "1234abcd-9999-8888-7777-666655554444"
        from urls import compute_dedupe_key
        # The identity comes from where the key came from. Under a Lever key
        # it's the path UUID, never an ashby_jid parameter...
        lever = f"https://jobs.lever.co/acme/{u_a}?ashby_jid={u_b}"
        self.assertEqual(posting_uuid(lever, "lever:1234abcd"), u_a)
        self.assertFalse(same_posting(lever, f"https://jobs.lever.co/acme/{u_b}",
                                      "lever:1234abcd"))
        # ...and without an explicit key it follows compute_dedupe_key, which
        # gives ashby_jid precedence on any host, so the two always agree.
        self.assertTrue(compute_dedupe_key(lever).startswith("ashby:"))
        self.assertEqual(posting_uuid(lever), u_b)
        ashby = f"https://acme.example/careers?ashby_jid={u_a}"
        self.assertEqual(posting_uuid(ashby), u_a)

    def test_seen_reports_the_api_level(self):
        body = self.client.get("/jobs/seen", query_string={"url": "https://boards.greenhouse.io/acme/jobs/1"}).get_json()
        self.assertEqual(body["api"], 2)

    def test_liveness_probe_stays_on_default_ports_and_never_redirects(self):
        import app as app_module
        from unittest import mock
        # non-default ports and non-http schemes aren't probed at all
        with mock.patch("urllib.request.OpenerDirector.open") as opened:
            for url in ("https://acme.example:8443/jobs/1", "ftp://acme.example/j",
                        "https://acme.example:99999/x"):
                self.assertFalse(app_module.is_url_dead(url), url)
            opened.assert_not_called()
        # a redirect is not followed and counts as "something is there"
        import urllib.error
        def redirect(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 302, "Found",
                                         {"Location": "http://internal.example/"}, None)
        with mock.patch("urllib.request.OpenerDirector.open", side_effect=redirect) as opened:
            self.assertFalse(app_module.is_url_dead("https://acme.example/jobs/1"))
            self.assertEqual(opened.call_count, 1)

    def test_upsert_looks_up_the_row_inside_its_write_transaction(self):
        # The row found must be the row written: the lookup runs after
        # BEGIN IMMEDIATE, so cleanup can't delete it (and a new posting
        # take its id) between the two.
        seen = []
        real = db._match_row
        def spy(conn, url, dk):
            seen.append(conn.in_transaction)
            return real(conn, url, dk)
        db._match_row = spy
        try:
            _job(1)
            _job(1)
        finally:
            db._match_row = real
        self.assertEqual(seen, [True, True])

    def test_strict_submissions_accept_the_eu_greenhouse_host(self):
        self._fake_scorer()
        self._fake_fetcher()
        resp = self.client.post("/jobs/score", json={
            "url": "https://job-boards.eu.greenhouse.io/acme/jobs/125", "strict": True})
        self.assertEqual(resp.status_code, 200)

    def test_strict_submissions_need_the_full_posting_id(self):
        calls = self._fake_scorer()
        self._fake_fetcher()
        partial = "https://jobs.ashbyhq.com/acme?ashby_jid=12345678"
        resp = self.client.post("/jobs/score", json={"url": partial, "strict": True})
        self.assertEqual(resp.status_code, 422)
        self.assertIs(resp.get_json()["scored"], False)
        full = "https://jobs.ashbyhq.com/acme/12345678-90ab-cdef-1234-567890abcdef"
        resp = self.client.post("/jobs/score", json={"url": full, "strict": True})
        self.assertEqual(resp.status_code, 200)   # the partial one didn't block it
        self.assertEqual(len(calls), 1)

    def test_strict_keys_come_from_the_full_lower_case_uuid(self):
        # A partial ashby_jid beside a full path UUID, or an upper-case UUID,
        # would key the same posting differently and pay for it twice.
        calls = self._fake_scorer()
        self._fake_fetcher()
        uuid = "abcdef12-90ab-cdef-1234-567890abcdef"
        for bad in (f"https://jobs.ashbyhq.com/acme/{uuid}?ashby_jid=12345678",
                    f"https://jobs.ashbyhq.com/acme/{uuid.upper()}",
                    f"https://jobs.lever.co/acme/{uuid.upper()}"):
            resp = self.client.post("/jobs/score", json={"url": bad, "strict": True})
            self.assertEqual(resp.status_code, 422, bad)
            self.assertIs(resp.get_json()["scored"], False)
        resp = self.client.post("/jobs/score", json={
            "url": f"https://jobs.ashbyhq.com/acme/{uuid}", "strict": True})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(calls), 1)

    # --- strict submissions read the listing themselves -----------------

    def test_strict_submission_scores_the_fetched_listing(self):
        calls = self._fake_scorer()
        fetched = self._fake_fetcher()
        url = "https://boards.greenhouse.io/acme/jobs/700"
        resp = self.client.post("/jobs/score", json={
            "url": url, "strict": True, "discovered_by": "mcp:hermes"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(fetched, [url])
        self.assertEqual(calls, [url])
        self.assertEqual(self.scored_with["title"], "Listed title")
        self.assertTrue(self.scored_with["description"].startswith("The listing's own text."))
        row = db.get_job(resp.get_json()["id"])
        self.assertEqual((row["title"], row["company"], row["posted_at"], row["discovered_by"]),
                         ("Listed title", "Acme", "2026-12-01", "mcp:hermes"))

    def test_strict_submission_refuses_client_text(self):
        calls = self._fake_scorer()
        fetched = self._fake_fetcher()
        url = "https://boards.greenhouse.io/acme/jobs/701"
        for extra in ({"description": "x" * 300}, {"title": "T"}, {"fit_score": 90},
                      {"analysis": {}}, {"force": True}, {"company": "C"}):
            resp = self.client.post("/jobs/score", json={"url": url, "strict": True, **extra})
            self.assertEqual(resp.status_code, 422, extra)
            self.assertIs(resp.get_json()["scored"], False)
        self.assertEqual((calls, fetched), ([], []))
        self.assertEqual(self._jobs("?status=all"), [])

    def test_strict_submission_of_a_gone_posting_stores_nothing(self):
        import adapters
        calls = self._fake_scorer()
        self._fake_fetcher(error=adapters.PostingGone("no such posting"))
        resp = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/acme/jobs/702", "strict": True})
        self.assertEqual(resp.status_code, 422)
        body = resp.get_json()
        self.assertIs(body["scored"], False)
        self.assertIs(body["gone"], True)
        self.assertEqual(calls, [])
        self.assertEqual(self._jobs("?status=all"), [])

    def test_strict_submission_fetch_failure_is_try_later(self):
        import urllib.error
        calls = self._fake_scorer()
        url = "https://boards.greenhouse.io/acme/jobs/703"
        for err in (urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None),
                    urllib.error.HTTPError(url, 403, "Forbidden", {}, None),
                    TimeoutError("timed out"), ValueError("unexpected response")):
            self._fake_fetcher(error=err)
            resp = self.client.post("/jobs/score", json={"url": url, "strict": True})
            self.assertEqual(resp.status_code, 502, err)
            self.assertIs(resp.get_json()["scored"], False)
            self.assertNotIn("gone", resp.get_json())
        self.assertEqual(calls, [])
        self.assertEqual(self._jobs("?status=all"), [])
        # the claim was released: a later attempt can go through
        self._fake_fetcher()
        resp = self.client.post("/jobs/score", json={"url": url, "strict": True})
        self.assertEqual(resp.status_code, 200)

    def test_strict_fetch_failure_says_what_the_ats_answered(self):
        import urllib.error
        self._fake_scorer()
        url = "https://boards.greenhouse.io/acme/jobs/705"
        cases = [
            (urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None),
             "HTTP 503 Service Unavailable"),
            (ValueError("the page carried no JobPosting data"),
             "ValueError: the page carried no JobPosting data"),
        ]
        for err, text in cases:
            self._fake_fetcher(error=err)
            body = self.client.post("/jobs/score", json={"url": url, "strict": True}).get_json()
            self.assertIn(text, body["error"])
            self.assertNotIn("rate_limited", body)
            self.assertIs(body["fetched"], True)

    def test_strict_rate_limit_is_reported_and_the_host_held_off(self):
        import io
        import urllib.error
        from unittest import mock
        calls = self._fake_scorer()
        url = "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/SRE_R705"
        requested = []

        def urlopen(req, timeout=None):
            requested.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests",
                                         {"Retry-After": "120"}, io.BytesIO(b"<html>slow down</html>"))
        with mock.patch("urllib.request.urlopen", urlopen), \
                mock.patch("adapters.workday._open_page", urlopen):
            first = self.client.post("/jobs/score", json={"url": url, "strict": True})
            other = url.replace("R705", "R706")
            second = self.client.post("/jobs/score", json={"url": other, "strict": True})
        self.assertEqual((first.status_code, second.status_code), (502, 502))
        one, two = first.get_json(), second.get_json()
        self.assertIn("HTTP 429 Too Many Requests", one["error"])
        self.assertEqual((one["rate_limited"], one["retry_after"], one["fetched"]), (True, 120, True))
        # The page said 429: the CXS endpoint was not tried instead.
        self.assertEqual(requested, [url])
        # The second posting on that host is refused without a request.
        self.assertEqual((two["rate_limited"], two["fetched"], two["scored"]), (True, False, False))
        self.assertLessEqual(two["retry_after"], 120)
        self.assertIn("acme.wd5.myworkdayjobs.com", two["error"])
        self.assertEqual(calls, [])

    def test_strict_refusal_without_retry_after_holds_off_an_hour(self):
        import urllib.error
        from adapters import _posting
        self._fake_scorer()
        url = "https://boards.greenhouse.io/acme/jobs/707"
        self._fake_fetcher(error=urllib.error.HTTPError(
            "https://boards-api.greenhouse.io/v1/boards/acme/jobs/707", 403, "Forbidden", {}, None))
        body = self.client.post("/jobs/score", json={"url": url, "strict": True}).get_json()
        self.assertEqual((body["rate_limited"], body["retry_after"]), (True, _posting.REFUSAL_COOLDOWN_SEC))
        self.assertIn("refused", body["error"])
        # keyed on the host that answered, not the submitted URL's
        self.assertIn("boards-api.greenhouse.io", _posting._cooldown_until)

    def test_strict_refusal_is_recorded_while_the_fetch_lock_is_held(self):
        # Otherwise a submission waiting on the lock could ask the host again
        # before the cooldown exists.
        import urllib.error
        import app as app_module
        self._fake_scorer()
        held = []
        real = app_module.adapters.note_refusal
        def spy(err, url=""):
            held.append(app_module._fetch_lock.locked())
            return real(err, url)
        app_module.adapters.note_refusal = spy
        self.addCleanup(setattr, app_module.adapters, "note_refusal", real)
        self._fake_fetcher(error=urllib.error.HTTPError(
            "https://boards-api.greenhouse.io/v1/boards/acme/jobs/708", 429, "Too Many Requests", {}, None))
        body = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/acme/jobs/708", "strict": True}).get_json()
        self.assertTrue(body["rate_limited"])
        self.assertEqual(held, [True])

    def test_strict_submission_of_a_non_posting_url(self):
        import adapters
        self._fake_scorer()
        self._fake_fetcher(error=adapters.NotAPostingURL("no board in this URL"))
        resp = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/embed/job_app?token=704", "strict": True})
        self.assertEqual(resp.status_code, 422)
        self.assertNotIn("gone", resp.get_json())

    def test_strict_submission_of_a_near_empty_listing(self):
        calls = self._fake_scorer()
        self._fake_fetcher(listing={"description": "Apply now."})
        resp = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/acme/jobs/705", "strict": True})
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(calls, [])
        self.assertEqual(self._jobs("?status=all"), [])

    def test_strict_submission_needs_https(self):
        calls = self._fake_scorer()
        fetched = self._fake_fetcher()
        resp = self.client.post("/jobs/score", json={
            "url": "http://boards.greenhouse.io/acme/jobs/707", "strict": True})
        self.assertEqual(resp.status_code, 422)
        self.assertEqual((calls, fetched), ([], []))

    def test_strict_submission_url_shape_checks(self):
        calls = self._fake_scorer()
        fetched = self._fake_fetcher()
        for url in ("https://[boards.greenhouse.io/acme/jobs/710",     # doesn't parse
                    "https://boards.greenhouse.io:443/acme/jobs/710",  # port
                    "https://u@boards.greenhouse.io/acme/jobs/710",    # user info
                    "https://Careers-Acme.icims.com/jobs/710/x/job"):  # host case
            resp = self.client.post("/jobs/score", json={"url": url, "strict": True})
            self.assertEqual(resp.status_code, 422, url)
            self.assertIs(resp.get_json()["scored"], False)
        self.assertEqual((calls, fetched), ([], []))
        ok = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/acme/jobs/710", "strict": True})
        self.assertEqual(ok.status_code, 200)

    def test_a_url_shape_refusal_from_the_adapter_is_not_fetched(self):
        import adapters
        self._fake_scorer()
        self._fake_fetcher(error=adapters.NotAPostingURL("no board"))
        resp = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/embed/job_app?token=711", "strict": True})
        self.assertEqual(resp.status_code, 422)
        self.assertIs(resp.get_json()["fetched"], False)

    def test_late_rank_write_needs_the_same_posting(self):
        # Two postings under one truncated key: a rank computed for one must
        # not land on the other, even when it holds the same id and key.
        a = "https://jobs.lever.co/acme/1234abcd-1111-2222-3333-444455556666"
        b = "https://jobs.lever.co/acme/1234abcd-9999-8888-7777-666655554444"
        jid = db.upsert_job(url=b, company="Acme", title="B", description="d" * 200,
                            ats_platform="lever", posted_at=None, discovered_by="poller",
                            fit_score=None, analysis_json=None)
        self.assertIsNone(db.update_rank_score(jid, 50.0, status="ranked",
                                               dedupe_key="lever:1234abcd", posting_url=a))
        self.assertEqual(db.update_rank_score(jid, 50.0, status="ranked",
                                              dedupe_key="lever:1234abcd", posting_url=b),
                         "ranked")

    def test_strict_submission_whose_ids_disagree_is_refused(self):
        # path says posting 111, gh_jid (which the key uses) says 222
        calls = self._fake_scorer()
        self._fake_fetcher(listing={"identity": "gh:111"})
        resp = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/acme/jobs/111?gh_jid=222", "strict": True})
        self.assertEqual(resp.status_code, 422)
        self.assertIs(resp.get_json()["fetched"], True)
        self.assertEqual(calls, [])
        self.assertEqual(self._jobs("?status=all"), [])
        # matching ids go through
        self._fake_fetcher(listing={"identity": "gh:708"})
        ok = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/acme/jobs/708", "strict": True})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["title"], "Listed title")

    def test_strict_fetch_waits_for_a_scoring_slot(self):
        import app as app_module
        self._fake_scorer()
        fetched = self._fake_fetcher()
        held = [app_module._scoring_slots.acquire(blocking=False)
                for _ in range(app_module.SCORING_CONCURRENCY)]
        try:
            resp = self.client.post("/jobs/score", json={
                "url": "https://boards.greenhouse.io/acme/jobs/709", "strict": True})
        finally:
            for ok in held:
                if ok:
                    app_module._scoring_slots.release()
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(fetched, [])   # no ATS request while busy

    def test_strict_submission_of_a_scored_posting_fetches_nothing(self):
        calls = self._fake_scorer()
        fetched = self._fake_fetcher()
        url = "https://boards.greenhouse.io/acme/jobs/706"
        db.upsert_job(url=url, company="Acme", title="T", description="d" * 200,
                      ats_platform="greenhouse", posted_at=None, discovered_by="poller",
                      fit_score=70, analysis_json="{}")
        resp = self.client.post("/jobs/score", json={"url": url, "strict": True})
        self.assertEqual(resp.status_code, 200)
        self.assertIs(resp.get_json()["cached"], True)
        self.assertEqual((calls, fetched), ([], []))

    def test_precomputed_scores_take_the_claim_too(self):
        import app as app_module
        url = "https://boards.greenhouse.io/acme/jobs/62"
        claim = app_module._scoring_identity(url)
        self.assertTrue(app_module._claim_scoring(claim))   # someone is scoring it
        try:
            resp = self.client.post("/jobs/score", json={
                "url": url, "title": "T", "fit_score": 55,
                "analysis": {"candidate_score": 55}})
        finally:
            with app_module._scoring_in_flight_lock:
                app_module._scoring_in_flight.discard(claim)
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(resp.get_json()["in_flight"])

    def test_scoring_concurrency_is_capped_in_the_job_store(self):
        import app as app_module
        calls = self._fake_scorer()
        taken = [app_module._scoring_slots.acquire(blocking=False)
                 for _ in range(app_module.SCORING_CONCURRENCY)]
        try:
            resp = self.client.post("/jobs/score", json={
                "url": "https://boards.greenhouse.io/acme/jobs/63", "title": "T",
                "description": "x" * 300})
        finally:
            for t in taken:
                if t:
                    app_module._scoring_slots.release()
        self.assertEqual(resp.status_code, 429)
        self.assertEqual((resp.get_json()["busy"], resp.get_json()["scored"]), (True, False))
        self.assertEqual(calls, [])
        # and the slot and claim are free again afterwards
        ok = self.client.post("/jobs/score", json={
            "url": "https://boards.greenhouse.io/acme/jobs/63", "title": "T",
            "description": "x" * 300})
        self.assertEqual(ok.status_code, 200)

    def test_scoring_claim_is_released_after_a_failure(self):
        self._fake_scorer(fail=True)
        body = {"url": "https://boards.greenhouse.io/acme/jobs/61", "title": "T",
                "description": "x" * 300}
        self.assertEqual(self.client.post("/jobs/score", json=body).status_code, 502)
        calls = self._fake_scorer()
        self.assertEqual(self.client.post("/jobs/score", json=body).status_code, 200)
        self.assertEqual(len(calls), 1)

    # -- write routes: JSON for API callers, redirect for the browser -------

    def test_dismiss_json_and_browser(self):
        a, b = _job(1), _job(2)
        resp = self.client.post(f"/jobs/{a}/dismiss", headers=JSON)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"id": a, "status": "closed"})
        resp = self.client.post(f"/jobs/{b}/dismiss", headers=BROWSER)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.client.post("/jobs/9999/dismiss", headers=JSON).status_code, 404)
        # the browser flow keeps its old no-op redirect for a missing id
        self.assertEqual(self.client.post("/jobs/9999/dismiss", headers=BROWSER).status_code, 302)

    def test_outcome_json(self):
        jid = _job(1)
        resp = self.client.post(f"/jobs/{jid}/outcome", headers=JSON,
                                data={"callback": "1", "notes": "phone screen"})
        self.assertEqual(resp.status_code, 200)
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual(row["callback"], 1)
        self.assertEqual(row["notes"], "phone screen")
        resp = self.client.post(f"/jobs/{jid}/outcome", headers=JSON, data={"rejected": "1"})
        self.assertEqual(resp.get_json()["status"], "closed")
        self.assertEqual(self.client.post("/jobs/9999/outcome", headers=JSON).status_code, 404)

    def test_outcome_json_patches_only_the_fields_sent(self):
        jid = _job(1)
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON,
                         data={"referral": "1", "notes": "met at a meetup"})
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON, data={"callback": "1"})
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["referral"], row["callback"], row["notes"]),
                         (1, 1, "met at a meetup"))
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON, data={"referral": "0"})
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["referral"], row["callback"]), (0, 1))

    def test_outcome_json_validates(self):
        jid = _job(1)
        self.assertEqual(self.client.post(f"/jobs/{jid}/outcome", headers=JSON,
                                          data={"offer": "maybe"}).status_code, 400)
        self.assertEqual(self.client.post(f"/jobs/{jid}/outcome", headers=JSON,
                                          data={}).status_code, 400)

    def test_outcome_save_from_an_old_page_is_refused(self):
        jid = _job(1)
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON, data={"rejected": "1", "notes": "n"})
        # a tab rendered before this release: no shown_* fields
        resp = self.client.post(f"/jobs/{jid}/outcome", headers=BROWSER, data={"callback": "on"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("stale_form=1", resp.headers["Location"])
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["rejected"], row["notes"], row["callback"]), (1, "n", 0))
        self.assertIn("Nothing was saved", self.client.get("/?stale_form=1").get_data(as_text=True))

    def test_expected_url_guards_every_write(self):
        jid = _job(1)
        other = "https://boards.greenhouse.io/acme/jobs/2"
        mine = "https://boards.greenhouse.io/acme/jobs/1?utm_source=agent"
        for path, data in (("dismiss", {}), ("apply", {}), ("outcome", {"offer": "1"})):
            resp = self.client.post(f"/jobs/{jid}/{path}", headers=JSON,
                                    data={**data, "expected_url": other})
            self.assertEqual(resp.status_code, 409, path)
            self.assertIn("url", resp.get_json())
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["status"], row["offer"]), ("discovered", None))
        resp = self.client.post(f"/jobs/{jid}/dismiss", headers=JSON,
                                data={"expected_url": mine})
        self.assertEqual(resp.get_json(), {"id": jid, "status": "closed"})

    def test_guarded_writes_check_the_key_in_the_write_itself(self):
        # The id now names a different posting by the time the write runs:
        # what _api_target saw no longer holds, and nothing may be written.
        jid = _job(1)
        url = "https://boards.greenhouse.io/acme/jobs/1"
        for pin in (("gh:999", url), ("gh:1", "https://boards.greenhouse.io/acme/jobs/1?x")):
            self.assertIsNone(db.patch_outcome(jid, {"offer": True}, pin=pin))
            self.assertFalse(db.set_status_guarded(jid, "closed", pin))
            self.assertFalse(db.mark_applied_guarded(jid, "b", pin))
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["status"], row["offer"]), ("discovered", None))
        self.assertEqual(db.patch_outcome(jid, {"rejected": True}, pin=("gh:1", url)), "closed")
        self.assertIsNone(db.patch_outcome(9999, {"offer": True}))

    def test_inbox_save_keeps_a_callback_date_set_by_the_api(self):
        jid = _job(1)
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON,
                         data={"callback": "1", "callback_at": "2026-12-20"})
        self.client.post(f"/jobs/{jid}/outcome", headers=BROWSER, data={
            "shown": "1", "shown_referral": "0", "shown_callback": "1",
            "shown_ghosted": "0", "shown_rejected": "0", "shown_offer": "0",
            "shown_notes": "", "callback": "on", "notes": "screen went well"})
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["callback_at"], row["notes"]), ("2026-12-20", "screen went well"))

    def test_cleanup_rechecks_eligibility_at_delete_time(self):
        stale, acted = _job(1), _job(2)
        rows = db.list_cleanup_candidates()
        self.assertEqual(sorted(r["id"] for r in rows), [stale, acted])
        # the user records an outcome while cleanup's liveness sweep runs
        self.client.post(f"/jobs/{acted}/outcome", headers=JSON, data={"notes": "recruiter call"})
        self.assertEqual(db.delete_cleanup_candidates(rows), 1)
        self.assertEqual(self.client.get(f"/jobs/{acted}").status_code, 200)
        self.assertEqual(self.client.get(f"/jobs/{stale}").status_code, 404)

    def test_cleanup_skips_a_reused_id(self):
        old = _job(1)
        swept = db.list_cleanup_candidates()
        # the swept row is deleted elsewhere and its id goes to a new posting
        with db.cursor() as conn:
            conn.execute("DELETE FROM jobs WHERE id = ?", (old,))
        new = _job(2)
        self.assertEqual(new, old)  # SQLite reused the id
        self.assertEqual(db.delete_cleanup_candidates(swept), 0)
        self.assertEqual(self.client.get(f"/jobs/{new}").status_code, 200)

    def test_browser_save_never_writes_callback_at_it_did_not_send(self):
        jid = _job(1)
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON, data={"callback_at": "2026-12-20"})
        db.upsert_outcome(jid, callback=True, callback_at=db.KEEP)
        self.assertEqual(self.client.get(f"/jobs/{jid}").get_json()["callback_at"], "2026-12-20")
        db.upsert_outcome(jid, callback=True, callback_at=None)  # an explicit clear still clears
        self.assertIsNone(self.client.get(f"/jobs/{jid}").get_json()["callback_at"])

    def test_inbox_badges_mcp_and_poller_postings(self):
        mcp, poller, plain = _job(1), _job(2), _job(3)
        with db.cursor() as conn:
            conn.execute("UPDATE jobs SET discovered_by = 'mcp:hermes' WHERE id = ?", (mcp,))
            conn.execute("UPDATE jobs SET discovered_by = 'poller:greenhouse' WHERE id = ?",
                         (poller,))
        page = self.client.get("/").get_data(as_text=True)
        rows = {}
        for chunk in page.split("<article")[1:]:
            for n in (1, 2, 3):
                if f"Role {n}<" in chunk or f"Role {n}\n" in chunk:
                    rows[n] = chunk
        self.assertEqual(set(rows), {1, 2, 3})
        self.assertEqual(rows[1].count("source-badge"), 1)
        self.assertEqual(rows[1].count("🔌"), 1)
        self.assertNotIn("🤖", rows[1])
        self.assertIn('title="Submitted over MCP by hermes"', rows[1])
        self.assertIn('aria-label="Submitted over MCP by hermes"', rows[1])
        self.assertEqual(rows[2].count("source-badge"), 1)
        self.assertEqual(rows[2].count("🤖"), 1)
        self.assertNotIn("🔌", rows[2])
        self.assertIn('title="Auto-discovered by greenhouse poller"', rows[2])
        self.assertIn('aria-label="Auto-discovered by greenhouse poller"', rows[2])
        self.assertNotIn("source-badge", rows[3])

    def test_mcp_badge_without_a_client_name(self):
        jid = _job(1)
        with db.cursor() as conn:
            conn.execute("UPDATE jobs SET discovered_by = 'mcp:' WHERE id = ?", (jid,))
        page = self.client.get("/").get_data(as_text=True)
        self.assertEqual(page.count("source-badge"), 1)
        self.assertEqual(page.count("🔌"), 1)
        self.assertIn('title="Submitted over MCP"', page)
        self.assertIn('aria-label="Submitted over MCP"', page)
        self.assertNotIn("Submitted over MCP by", page)

    def test_stale_inbox_form_does_not_undo_an_api_rejection(self):
        jid = _job(1)
        self.client.post(f"/jobs/{jid}/apply", headers=JSON)
        # the inbox renders the outcome form (nothing recorded yet)...
        page = self.client.get("/?status=applied").get_data(as_text=True)
        self.assertIn('name="shown_rejected" value="0"', page)
        # ...an MCP client records a rejection...
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON, data={"rejected": "1"})
        # ...and the user submits the open form, having only ticked callback.
        self.client.post(f"/jobs/{jid}/outcome", headers=BROWSER, data={
            "shown": "1", "shown_referral": "0", "shown_callback": "0",
            "shown_ghosted": "0", "shown_rejected": "0", "shown_offer": "0",
            "shown_notes": "", "callback": "on", "notes": ""})
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["rejected"], row["callback"], row["status"]), (1, 1, "closed"))

    def test_inbox_form_can_still_untick_and_edit_notes(self):
        jid = _job(1)
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON, data={"referral": "1", "notes": "a"})
        self.client.post(f"/jobs/{jid}/outcome", headers=BROWSER, data={
            "shown": "1", "shown_referral": "1", "shown_callback": "0",
            "shown_ghosted": "0", "shown_rejected": "0", "shown_offer": "0",
            "shown_notes": "a", "notes": "b"})
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["referral"], row["notes"]), (0, "b"))

    def test_ids_beyond_sqlite_range_are_404_not_500(self):
        big = 2**63
        self.assertEqual(self.client.get(f"/jobs/{big}").status_code, 404)
        self.assertEqual(self.client.get(f"/jobs/{big - 1}").status_code, 404)
        for path in ("dismiss", "apply", "outcome"):
            resp = self.client.post(f"/jobs/{big}/{path}", headers=JSON, data={"offer": "1"})
            self.assertEqual(resp.status_code, 404, path)

    def test_expected_url_must_match_the_full_uuid(self):
        u1 = "https://jobs.lever.co/acme/1234abcd-1111-2222-3333-444455556666"
        u2 = "https://jobs.lever.co/acme/1234abcd-9999-8888-7777-666655554444"
        jid = db.upsert_job(url=u1, company="Acme", title="Role", description="d" * 200,
                            ats_platform="lever", posted_at=None, discovered_by="test",
                            fit_score=70, analysis_json="{}")
        # the truncated keys collide: the key is known, but no row is u2's posting...
        seen = self.client.get("/jobs/seen", query_string={"url": u2}).get_json()
        self.assertEqual((seen["seen"], seen["id"]), (True, None))
        # ...but a write aimed at the other posting is refused
        resp = self.client.post(f"/jobs/{jid}/dismiss", headers=JSON, data={"expected_url": u2})
        self.assertEqual(resp.status_code, 409)
        resp = self.client.post(f"/jobs/{jid}/dismiss", headers=JSON, data={"expected_url": u1})
        self.assertEqual(resp.status_code, 200)

    def test_tracking_uuids_are_not_the_posting_uuid(self):
        uuid_a = "1234abcd-1111-2222-3333-444455556666"
        uuid_b = "99999999-8888-7777-6666-555544443333"
        stored = f"https://jobs.ashbyhq.com/acme/{uuid_a}"
        jid = db.upsert_job(url=stored, company="Acme", title="Role", description="d" * 200,
                            ats_platform="ashby", posted_at=None, discovered_by="test",
                            fit_score=70, analysis_json="{}")
        wrapper = f"https://acme.example/careers?utm_source={uuid_b}&ashby_jid={uuid_a}"
        resp = self.client.post(f"/jobs/{jid}/dismiss", headers=JSON, data={"expected_url": wrapper})
        self.assertEqual(resp.status_code, 200, resp.get_json())

    def test_uuids_are_compared_only_for_truncated_keys(self):
        jid = _job(7)
        a = "https://acme.example/careers/1234abcd-1111-2222-3333-444455556666?gh_jid=7"
        b = "https://acme.example/jobs/99999999-8888-7777-6666-555544443333?gh_jid=7"
        for url in (a, b):
            resp = self.client.post(f"/jobs/{jid}/outcome", headers=JSON,
                                    data={"notes": "x", "expected_url": url})
            self.assertEqual(resp.status_code, 200, url)

    def test_unparseable_stored_url_does_not_crash_the_guard(self):
        odd = "https://[example.com/job"
        jid = db.upsert_job(url=odd, company="Acme", title="Role", description="d" * 200,
                            ats_platform=None, posted_at=None, discovered_by="test",
                            fit_score=70, analysis_json="{}")
        resp = self.client.post(f"/jobs/{jid}/dismiss", headers=JSON, data={"expected_url": odd})
        self.assertEqual(resp.status_code, 200)

    def test_apply_losing_to_a_rejection_says_so(self):
        jid = _job(1)
        url = "https://boards.greenhouse.io/acme/jobs/1"
        real = db.mark_applied_guarded
        def reject_first(job_id, branch, pin=None):
            # the rejection commits between the handler's check and its write
            db.patch_outcome(job_id, {"rejected": True})
            return real(job_id, branch, pin)
        db.mark_applied_guarded = reject_first
        try:
            resp = self.client.post(f"/jobs/{jid}/apply", headers=JSON, data={"expected_url": url})
        finally:
            db.mark_applied_guarded = real
        self.assertEqual(resp.status_code, 409)
        self.assertIn("rejection", resp.get_json()["error"])

    def test_write_is_pinned_to_the_checked_row(self):
        # Two postings share a truncated key; the checked row is deleted and
        # its id reused by the other before the write commits.
        u1 = "https://jobs.lever.co/acme/1234abcd-1111-2222-3333-444455556666"
        u2 = "https://jobs.lever.co/acme/1234abcd-9999-8888-7777-666655554444"
        mk = lambda u: db.upsert_job(url=u, company="Acme", title="Role", description="d" * 200,
                                     ats_platform="lever", posted_at=None, discovered_by="test",
                                     fit_score=70, analysis_json="{}")
        jid = mk(u1)
        pin = (db.get_job(jid)["dedupe_key"], u1)
        with db.cursor() as conn:
            conn.execute("DELETE FROM jobs WHERE id = ?", (jid,))
        self.assertEqual(mk(u2), jid)              # same id, same truncated key
        self.assertFalse(db.set_status_guarded(jid, "closed", pin))
        self.assertIsNone(db.patch_outcome(jid, {"offer": True}, pin=pin))
        self.assertFalse(db.mark_applied_guarded(jid, "b", pin))
        self.assertEqual(db.get_job(jid)["status"], "discovered")

    def test_apply_refuses_over_a_recorded_rejection(self):
        jid = _job(1)
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON, data={"rejected": "1"})
        resp = self.client.post(f"/jobs/{jid}/apply", headers=JSON)
        self.assertEqual(resp.status_code, 409)
        self.assertIn("rejection", resp.get_json()["error"])
        self.assertEqual(self.client.get(f"/jobs/{jid}").get_json()["status"], "closed")
        self.assertFalse(db.mark_applied_guarded(jid, "b"))  # the SQL guard holds too

    def test_apply_only_from_open_jobs(self):
        jid = _job(1)
        self.assertEqual(self.client.post(f"/jobs/{jid}/apply", headers=JSON,
                                          data={"branch": "b1"}).status_code, 200)
        again = self.client.post(f"/jobs/{jid}/apply", headers=JSON, data={"branch": "b2"})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.get_json()["branch"], "b1")      # not rewritten
        other = _job(2)
        self.client.post(f"/jobs/{other}/dismiss", headers=JSON)
        late = self.client.post(f"/jobs/{other}/apply", headers=JSON)
        self.assertEqual(late.status_code, 409)                  # the dismissal stands
        self.assertEqual(self.client.get(f"/jobs/{other}").get_json()["status"], "closed")
        self.assertFalse(db.mark_applied_guarded(other, "b"))   # and in SQL too

    def test_apply_json_and_second_apply_keeps_outcome(self):
        jid = _job(1)
        resp = self.client.post(f"/jobs/{jid}/apply", headers=JSON)
        self.assertEqual(resp.get_json(), {"id": jid, "status": "applied"})
        self.client.post(f"/jobs/{jid}/outcome", headers=JSON,
                         data={"callback": "1", "referral": "1"})
        self.client.post(f"/jobs/{jid}/apply", headers=BROWSER)
        row = self.client.get(f"/jobs/{jid}").get_json()
        self.assertEqual((row["callback"], row["referral"]), (1, 1))
        self.assertEqual(self.client.post("/jobs/9999/apply", headers=JSON).status_code, 404)
        self.assertEqual(self.client.post(f"/jobs/{jid}/apply", headers=BROWSER).status_code, 302)


if __name__ == "__main__":
    unittest.main()
