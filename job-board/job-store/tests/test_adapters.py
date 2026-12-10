"""Adapter smoke tests.

Run with either:
    python3 -m unittest discover -s tests
    python3 -m pytest tests/        # if pytest is installed

These tests mock the network layer (`_http_json`) so they make no real HTTP
calls and need no credentials.
"""

import os
import sys
import unittest
import urllib.error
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

        # "S22" appearing elsewhere in a refusal page is not the removal code.
        refused = [err403(b"<html>Access denied (ref S22)</html>") for _ in range(n)]
        with mock.patch.object(workday, "_http_json", side_effect=refused), \
             mock.patch.object(workday.time, "sleep"):
            for _ in range(n):
                with self.assertRaises(urllib.error.HTTPError):
                    workday.fetch_description(dict(self.JOB))
            with self.assertRaisesRegex(RuntimeError, "in a row"):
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

    def test_back_to_back_calls_to_one_host_are_spaced(self):
        other = dict(self.JOB, _host="other.wd5.myworkdayjobs.com")
        with mock.patch.object(workday, "_http_json", return_value=self.BODY), \
             mock.patch.object(workday.time, "monotonic", return_value=100.0), \
             mock.patch.object(workday.time, "sleep") as sleep:
            workday.fetch_description(dict(self.JOB))
            workday.fetch_description(other)          # different host: no wait
            sleep.assert_not_called()
            workday.fetch_description(dict(self.JOB))  # same host, no time passed
        sleep.assert_called_once_with(workday.DETAIL_MIN_INTERVAL_SEC)


if __name__ == "__main__":
    unittest.main()
