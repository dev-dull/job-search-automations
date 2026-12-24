"""Adapter smoke tests.

Run with either:
    python3 -m unittest discover -s tests
    python3 -m pytest tests/        # if pytest is installed

These tests mock the network layer (`_http_json`) so they make no real HTTP
calls and need no credentials.
"""

import io
import os
import sys
import unittest
import urllib.error
import urllib.request
from unittest import mock

# Make the job-store package root importable when the test is run directly
# (e.g. `python3 -m unittest discover -s tests`) without an installed package.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adapters import workday  # noqa: E402


def _page(start, count, total):
    """Build a CXS-shaped list response with `count` postings starting at
    req number `start`. Only the first page carries a non-zero `total`,
    mirroring the real Workday CXS API (see issue #41)."""
    postings = [
        {
            "externalPath": f"/job/Remote/Engineer_JR{start + i:07d}",
            "title": f"Engineer {start + i}",
            "locationsText": "Remote",
            "startDate": "2026-06-01",
        }
        for i in range(count)
    ]
    return {"jobPostings": postings, "total": total}


class WorkdayPaginationTest(unittest.TestCase):
    IDENT = {
        "host": "nvidia.wd5.myworkdayjobs.com",
        "site": "NVIDIAExternalCareerSite",
        "lang": "en-US",
    }

    def test_total_latched_from_first_page(self):
        """Regression for #41: the CXS API only returns `total` on page 1
        (later pages report total=0). The loop must latch the first page's
        total and keep paginating, rather than terminating at offset 20."""
        # Two pages: page 1 advertises total=40, page 2 reports total=0
        # (as the real API does). Both pages carry 20 real postings.
        pages = [
            _page(start=1, count=workday.PAGE_SIZE, total=40),
            _page(start=21, count=workday.PAGE_SIZE, total=0),
        ]
        with mock.patch.object(workday, "_http_json", side_effect=pages) as m:
            jobs = workday.list_jobs(self.IDENT)

        # Both pages processed -> 40 postings, not 20.
        self.assertEqual(len(jobs), 40)
        # Exactly two list calls were made (offset=0, offset=20), then the
        # latched total=40 stops the walk.
        self.assertEqual(m.call_count, 2)
        # Postings from both pages are present.
        titles = {j["title"] for j in jobs}
        self.assertIn("Engineer 1", titles)
        self.assertIn("Engineer 40", titles)

    def test_empty_page_terminates_when_total_unknown(self):
        """If a tenant never reports a usable `total`, the `if not items`
        guard still terminates the walk once the API runs out of postings."""
        pages = [
            _page(start=1, count=workday.PAGE_SIZE, total=0),
            _page(start=21, count=workday.PAGE_SIZE, total=0),
            {"jobPostings": [], "total": 0},  # walked off the end
        ]
        with mock.patch.object(workday, "_http_json", side_effect=pages) as m:
            jobs = workday.list_jobs(self.IDENT)

        self.assertEqual(len(jobs), 40)
        self.assertEqual(m.call_count, 3)

    def test_max_pages_caps_runaway_walk(self):
        """A tenant whose `total` exceeds the safety cap stops at
        MAX_PAGES * PAGE_SIZE rather than walking forever."""
        big_total = (workday.MAX_PAGES + 5) * workday.PAGE_SIZE

        def _always_full(url, *, method="GET", body=None):
            return _page(start=body["offset"] + 1, count=workday.PAGE_SIZE,
                         total=big_total)

        with mock.patch.object(workday, "_http_json", side_effect=_always_full) as m:
            jobs = workday.list_jobs(self.IDENT)

        self.assertEqual(len(jobs), workday.MAX_PAGES * workday.PAGE_SIZE)
        self.assertEqual(m.call_count, workday.MAX_PAGES)



# setUp below replaces _http_page; these tests need the real one.
_REAL_HTTP_PAGE = workday._http_page


def _ld_page(description="Run the platform. " * 20, **extra):
    import json
    ld = {"@context": "http://schema.org", "@type": "JobPosting",
          "title": "Engineer", "description": description,
          "datePosted": "2026-12-04", **extra}
    return f'<html><script type="application/ld+json">{json.dumps(ld)}</script></html>'


def _http_error(code, body=b"", headers=None):
    import io
    return urllib.error.HTTPError("https://acme.wd1.myworkdayjobs.com/x", code, "err",
                                  headers or {}, io.BytesIO(body))


class WorkdayFetchDescriptionTest(unittest.TestCase):
    """Detail fetches are spaced out per host; a transient failure is retried
    once; a persistent or permanent one RAISES so the poller records the real
    cause instead of "description too short to score"."""

    JOB = {"_host": "acme.wd1.myworkdayjobs.com", "_site": "External",
           "_external_path": "/job/Remote/Engineer_JR1"}
    BODY = {"jobPostingInfo": {"jobDescription": "<p>" + "x" * 300 + "</p>"}}

    def setUp(self):
        workday._last_detail_at.clear()
        workday._detail_failures.clear()
        # By default the public page answers without a JobPosting block, so
        # these tests exercise the CXS fallback as before. Spacing is tested
        # on its own below; elsewhere it would add a sleep between the page
        # and the CXS call.
        for p in (mock.patch.object(workday, "_http_page", side_effect=self._no_ld_page),
                  mock.patch.object(workday, "DETAIL_MIN_INTERVAL_SEC", 0)):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _no_ld_page(url):
        return "<html><body>Careers</body></html>", url

    def test_transient_failure_is_retried(self):
        with mock.patch.object(workday, "_http_json",
                               side_effect=[OSError("429 Too Many Requests"), self.BODY]) as m, \
             mock.patch.object(workday.time, "sleep") as sleep:
            desc = workday.fetch_description(dict(self.JOB))
        self.assertEqual(m.call_count, 2)
        self.assertIn(mock.call(workday.DETAIL_RETRY_DELAY_SEC), sleep.call_args_list)
        self.assertGreaterEqual(len(desc), 300)

    def test_persistent_failure_raises_the_cause(self):
        with mock.patch.object(workday, "_http_json", side_effect=OSError("timed out")) as m, \
             mock.patch.object(workday.time, "sleep"):
            with self.assertRaisesRegex(OSError, "timed out"):
                workday.fetch_description(dict(self.JOB))
        self.assertEqual(m.call_count, 2)

    def test_permanent_failure_is_not_retried(self):
        gone = urllib.error.HTTPError("u", 404, "Not Found", None, None)
        with mock.patch.object(workday, "_http_json", side_effect=gone) as m, \
             mock.patch.object(workday.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                workday.fetch_description(dict(self.JOB))
        self.assertEqual(m.call_count, 1)
        sleep.assert_not_called()

    def test_success_needs_no_retry(self):
        with mock.patch.object(workday, "_http_json", return_value=self.BODY) as m, \
             mock.patch.object(workday.time, "sleep") as sleep:
            workday.fetch_description(dict(self.JOB))
        self.assertEqual(m.call_count, 1)
        sleep.assert_not_called()

    def test_host_is_skipped_after_consecutive_failures(self):
        n = workday.DETAIL_MAX_CONSECUTIVE_FAILURES
        with mock.patch.object(workday, "_http_json", side_effect=OSError("timed out")) as m, \
             mock.patch.object(workday.time, "sleep"):
            for _ in range(n):
                with self.assertRaises(OSError):
                    workday.fetch_description(dict(self.JOB))
            calls = m.call_count
            with self.assertRaisesRegex(RuntimeError, "in a row"):
                workday.fetch_description(dict(self.JOB))
            self.assertEqual(m.call_count, calls)  # no request once tripped
            # another host is unaffected
            other = dict(self.JOB, _host="other.wd5.myworkdayjobs.com")
            with self.assertRaises(OSError):
                workday.fetch_description(other)

    def test_success_resets_and_404s_do_not_count(self):
        gone = urllib.error.HTTPError("u", 404, "Not Found", None, None)
        n = workday.DETAIL_MAX_CONSECUTIVE_FAILURES
        effects = [OSError("x"), OSError("x")] * (n - 1) + [self.BODY] + [gone] * (n + 1)
        with mock.patch.object(workday, "_http_json", side_effect=effects), \
             mock.patch.object(workday.time, "sleep"):
            for _ in range(n - 1):
                with self.assertRaises(OSError):
                    workday.fetch_description(dict(self.JOB))
            workday.fetch_description(dict(self.JOB))  # success resets
            for _ in range(n + 1):  # removed postings never trip the breaker
                with self.assertRaises(urllib.error.HTTPError):
                    workday.fetch_description(dict(self.JOB))

    def test_workday_removal_403_does_not_count_but_refusal_does(self):
        import io
        n = workday.DETAIL_MAX_CONSECUTIVE_FAILURES

        def err403(body):
            return urllib.error.HTTPError("u", 403, "Forbidden", None, io.BytesIO(body))

        removed = [err403(b'{"errorCode":"S22"}') for _ in range(n + 1)]
        with mock.patch.object(workday, "_http_json", side_effect=removed), \
             mock.patch.object(workday.time, "sleep"):
            for _ in range(n + 1):
                with self.assertRaises(urllib.error.HTTPError):
                    workday.fetch_description(dict(self.JOB))
        self.assertEqual(workday._detail_failures.get(self.JOB["_host"], 0), 0)

        # "S22" appearing elsewhere in a refusal page is not the removal code,
        # and a refusal stops the host at once (#107).
        refused = [err403(b"<html>Access denied (ref S22)</html>")]
        with mock.patch.object(workday, "_http_json", side_effect=refused), \
             mock.patch.object(workday.time, "sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                workday.fetch_description(dict(self.JOB))
            with self.assertRaisesRegex(RuntimeError, "rate-limited or refused"):
                workday.fetch_description(dict(self.JOB))

    def test_malformed_response_counts_and_does_not_reset(self):
        n = workday.DETAIL_MAX_CONSECUTIVE_FAILURES
        with mock.patch.object(workday, "_http_json",
                               side_effect=[OSError("x"), OSError("x")] + [["not", "a", "dict"]] * n), \
             mock.patch.object(workday.time, "sleep"):
            with self.assertRaises(OSError):
                workday.fetch_description(dict(self.JOB))
            for _ in range(n - 1):
                with self.assertRaises(ValueError):
                    workday.fetch_description(dict(self.JOB))
            with self.assertRaisesRegex(RuntimeError, "in a row"):
                workday.fetch_description(dict(self.JOB))

    def test_public_page_first_and_no_cxs_call(self):
        with mock.patch.object(workday, "_http_page",
                               side_effect=lambda u: (_ld_page(), u)) as page, \
             mock.patch.object(workday, "_http_json") as cxs:
            desc = workday.fetch_description(dict(self.JOB))
        self.assertTrue(desc.startswith("Run the platform."))
        page.assert_called_once_with(
            "https://acme.wd1.myworkdayjobs.com/External/job/Remote/Engineer_JR1")
        cxs.assert_not_called()

    def test_listing_url_is_used_for_the_page(self):
        job = dict(self.JOB, url="https://acme.wd1.myworkdayjobs.com/en-US/External/job/Remote/Engineer_JR1")
        with mock.patch.object(workday, "_http_page",
                               side_effect=lambda u: (_ld_page(), u)) as page:
            workday.fetch_description(job)
        page.assert_called_once_with(job["url"])

    def test_redirected_page_falls_back_to_cxs(self):
        with mock.patch.object(workday, "_http_page", side_effect=lambda u: (
                _ld_page(), "https://acme.wd1.myworkdayjobs.com/External")), \
             mock.patch.object(workday, "_http_json", return_value=self.BODY) as cxs:
            workday.fetch_description(dict(self.JOB))
        cxs.assert_called_once()

    def test_page_redirected_to_another_tenant_falls_back_to_cxs(self):
        # Same path on another host is another tenant's posting: not ours.
        with mock.patch.object(workday, "_http_page", side_effect=lambda u: (
                _ld_page(), u.replace("acme.wd1", "other.wd1"))), \
             mock.patch.object(workday, "_http_json", return_value=self.BODY) as cxs:
            self.assertEqual(workday.fetch_description(dict(self.JOB)), "x" * 300)
        cxs.assert_called_once()

    def test_a_stopped_host_is_not_listed_again_this_run(self):
        workday._detail_failures["acme.wd1.myworkdayjobs.com"] = \
            workday.DETAIL_MAX_CONSECUTIVE_FAILURES
        with mock.patch.object(workday, "_http_json") as cxs:
            with self.assertRaisesRegex(RuntimeError, "earlier this run"):
                workday.list_jobs({"host": "acme.wd1.myworkdayjobs.com", "site": "Other"})
        cxs.assert_not_called()

    def test_a_refused_listing_stops_the_host(self):
        with mock.patch.object(workday, "_http_json", side_effect=_http_error(429)):
            with self.assertRaises(urllib.error.HTTPError):
                workday.list_jobs({"host": "acme.wd1.myworkdayjobs.com", "site": "External"})
        with mock.patch.object(workday, "_http_json") as cxs:
            with self.assertRaisesRegex(RuntimeError, "earlier this run"):
                workday.list_jobs({"host": "acme.wd1.myworkdayjobs.com", "site": "Other"})
        cxs.assert_not_called()

    def test_page_redirects_are_followed_only_on_the_same_host_over_https(self):
        handler = workday._SameHostRedirects()
        req = urllib.request.Request("https://acme.wd1.myworkdayjobs.com/External/job/X")
        for elsewhere in ("https://other.wd1.myworkdayjobs.com/External/job/X",
                          "http://acme.wd1.myworkdayjobs.com/External/job/X",
                          "https://acme.wd1.myworkdayjobs.com:8443/External/job/X",
                          "https://acme.wd1.myworkdayjobs.com:bad/External/job/X"):
            fp = io.BytesIO()
            with self.assertRaises(workday._OffHostRedirect):
                handler.redirect_request(req, fp, 302, "Found", {}, elsewhere)
            self.assertTrue(fp.closed)
        ok = handler.redirect_request(req, io.BytesIO(), 302, "Found", {},
                                      "https://acme.wd1.myworkdayjobs.com/External")
        self.assertEqual(ok.full_url, "https://acme.wd1.myworkdayjobs.com/External")

    def test_off_host_redirect_or_missing_page_reads_as_no_page_data(self):
        url = "https://acme.wd1.myworkdayjobs.com/External/job/X"
        for raised in (workday._OffHostRedirect("https://elsewhere.example.com/"),
                       _http_error(404), _http_error(410)):
            with mock.patch.object(workday, "_open_page", side_effect=raised):
                self.assertEqual(_REAL_HTTP_PAGE(url), ("", url))
        with mock.patch.object(workday, "_open_page", side_effect=_http_error(429)):
            with self.assertRaises(urllib.error.HTTPError):
                _REAL_HTTP_PAGE(url)

    def test_liveness_check_does_not_ask_a_held_off_host(self):
        from adapters import _posting
        _posting._cooldown_until["acme.wd1.myworkdayjobs.com"] = float("inf")
        self.addCleanup(_posting._cooldown_until.clear)
        with mock.patch.object(workday, "_http_json") as cxs:
            self.assertIsNone(workday.posting_dead(
                "https://acme.wd1.myworkdayjobs.com/External/job/Remote/Engineer_JR1"))
        cxs.assert_not_called()

    def test_rate_limit_is_not_retried_and_stops_the_host(self):
        for limited in (_http_error(429), _http_error(403, b"<html>blocked</html>")):
            workday._detail_failures.clear()
            with mock.patch.object(workday, "_http_page", side_effect=limited) as page, \
                 mock.patch.object(workday, "_http_json") as cxs, \
                 mock.patch.object(workday.time, "sleep") as sleep:
                with self.assertRaises(urllib.error.HTTPError):
                    workday.fetch_description(dict(self.JOB))
                with self.assertRaisesRegex(RuntimeError, "rate-limited or refused"):
                    workday.fetch_description(dict(self.JOB))
            self.assertEqual(page.call_count, 1)   # no retry, nothing after
            cxs.assert_not_called()                # and never the other endpoint
            sleep.assert_not_called()

    def test_cxs_rate_limit_also_stops_the_host(self):
        with mock.patch.object(workday, "_http_json", side_effect=_http_error(429)) as cxs:
            with self.assertRaises(urllib.error.HTTPError):
                workday.fetch_description(dict(self.JOB))
            with self.assertRaises(RuntimeError):
                workday.fetch_description(dict(self.JOB))
        self.assertEqual(cxs.call_count, 1)

    def test_removed_page_does_not_count(self):
        with mock.patch.object(workday, "_http_page", side_effect=_http_error(404)), \
             mock.patch.object(workday, "_http_json") as cxs:
            with self.assertRaises(urllib.error.HTTPError):
                workday.fetch_description(dict(self.JOB))
        cxs.assert_not_called()
        self.assertEqual(workday._detail_failures.get(self.JOB["_host"], 0), 0)

    def test_back_to_back_calls_to_one_host_are_spaced(self):
        other = dict(self.JOB, _host="other.wd5.myworkdayjobs.com")
        with mock.patch.object(workday, "_http_json", return_value=self.BODY), \
             mock.patch.object(workday, "DETAIL_MIN_INTERVAL_SEC", 1.0), \
             mock.patch.object(workday, "_http_page", side_effect=lambda u: (_ld_page(), u)), \
             mock.patch.object(workday.time, "monotonic", return_value=100.0), \
             mock.patch.object(workday.time, "sleep") as sleep:
            workday.fetch_description(dict(self.JOB))
            workday.fetch_description(other)          # different host: no wait
            sleep.assert_not_called()
            workday.fetch_description(dict(self.JOB))  # same host, no time passed
        sleep.assert_called_once_with(1.0)


if __name__ == "__main__":
    unittest.main()
