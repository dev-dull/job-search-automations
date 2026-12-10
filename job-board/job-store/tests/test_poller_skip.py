"""Skip-when-seen tests (issue #71).

The poller used to STOP at the first already-seen posting, assuming listings
are strictly newest-first — Workday re-bumps seen postings above new ones and
Rippling documents no ordering, so anything below the first seen item was
permanently invisible (the JR2019408 miss). It now walks the whole fetched
window, skipping seen postings by DEDUPE KEY so plugin-discovered URL variants
count as seen.

Run with: python3 -m unittest discover -s tests
"""

import io
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import poller  # noqa: E402
from urls import compute_dedupe_key  # noqa: E402


def _gh(n, title="T"):
    return {"url": f"https://boards.greenhouse.io/x/jobs/{n}", "title": f"{title}{n}",
            "description": "d" * 200, "posted_at": None, "location": "United States"}


def _fake_adapter(jobs):
    mod = types.SimpleNamespace()
    mod.list_jobs = lambda identifier: [dict(j) for j in jobs]
    mod.fetch_description = lambda job: job.get("description") or ""
    return mod


def _target():
    return {"id": 1, "name": "T", "ats_platform": "fake",
            "ats_identifier_parsed": {}, "deny_list": []}


def _run(jobs, seen_keys, **kw):
    scored = []
    def fake_post(backend, job, name):
        scored.append(job["url"])
        return True, {"fit_score": 80}
    with mock.patch.dict(poller.ADAPTERS, {"fake": _fake_adapter(jobs)}), \
         mock.patch.object(poller, "_post_score", side_effect=fake_post), \
         mock.patch.object(poller, "_post_json", return_value={}):
        summary = poller.poll_target(
            _target(), backend="http://x", seen_keys=seen_keys,
            dry_run=False, max_new=kw.get("max_new"),
            location_allowlist=["United States"], location_denylist=[])
    return summary, scored


class SkipWhenSeenTest(unittest.TestCase):
    def test_interleaved_seen_does_not_hide_new(self):
        # The issue's acceptance case: [seen, new, seen, new] -> BOTH new
        # postings scored; the old stop-at-first-seen scored neither.
        jobs = [_gh(1), _gh(2), _gh(3), _gh(4)]
        seen = {compute_dedupe_key(jobs[0]["url"]),
                compute_dedupe_key(jobs[2]["url"])}
        summary, scored = _run(jobs, seen)
        self.assertEqual(scored, [jobs[1]["url"], jobs[3]["url"]])
        self.assertEqual(summary["skipped_seen"], 2)
        self.assertEqual(summary["scored"], 2)

    def test_url_variants_count_as_seen(self):
        # Plugin stored the locale-less Workday URL; the adapter emits the
        # en-US variant. Key matching must treat them as the same posting.
        plugin_stored = ("https://nvidia.wd5.myworkdayjobs.com/"
                         "NVIDIAExternalCareerSite/job/US-CA/Slug_JR2019408")
        adapter_emits = {"url": ("https://nvidia.wd5.myworkdayjobs.com/en-US/"
                                 "NVIDIAExternalCareerSite/job/US-CA/Slug_JR2019408"),
                         "title": "T", "description": "d" * 200,
                         "posted_at": None, "location": "United States"}
        seen = {compute_dedupe_key(plugin_stored)}
        summary, scored = _run([adapter_emits], seen)
        self.assertEqual(scored, [])
        self.assertEqual(summary["skipped_seen"], 1)

    def test_max_new_still_caps(self):
        jobs = [_gh(i) for i in range(1, 6)]
        summary, scored = _run(jobs, set(), max_new=2)
        self.assertEqual(len(scored), 2)
        self.assertTrue(summary["max_new_reached"])

    def test_scored_postings_join_the_seen_set(self):
        # Same posting appearing twice in one walk scores once.
        jobs = [_gh(1), _gh(1)]
        seen = set()
        summary, scored = _run(jobs, seen)
        self.assertEqual(len(scored), 1)
        self.assertEqual(summary["skipped_seen"], 1)
        self.assertIn(compute_dedupe_key(jobs[0]["url"]), seen)


class SeenKeysFetchTest(unittest.TestCase):
    def test_prefers_backend_keys(self):
        with mock.patch.object(poller, "_get_json",
                               return_value={"urls": ["https://x/1"],
                                             "dedupe_keys": ["gh:1", "wd:h:JR2", None]}):
            self.assertEqual(poller._seen_keys("http://x"), {"gh:1", "wd:h:JR2"})

    def test_computes_from_urls_for_older_backends(self):
        with mock.patch.object(poller, "_get_json",
                               return_value={"urls": ["https://boards.greenhouse.io/x/jobs/7"]}):
            self.assertEqual(poller._seen_keys("http://x"), {"gh:7"})


class DetailFetchFailureTest(unittest.TestCase):
    """An adapter whose fetch_description raises (Workday, after its retry)
    must surface the real cause in the run summary, not "description too
    short to score"."""

    def test_raised_cause_reaches_the_summary(self):
        job = dict(_gh(1), description="")
        adapter = _fake_adapter([job])
        def boom(_job):
            raise OSError("429 Too Many Requests")
        adapter.fetch_description = boom
        with mock.patch.dict(poller.ADAPTERS, {"fake": adapter}), \
             mock.patch.object(poller, "_post_score") as post, \
             mock.patch.object(poller, "_post_json", return_value={}):
            summary = poller.poll_target(
                _target(), backend="http://x", seen_keys=set(), dry_run=False,
                max_new=None, location_allowlist=["United States"],
                location_denylist=[])
        post.assert_not_called()
        self.assertEqual(summary["errors"], 1)
        self.assertIn("429 Too Many Requests", " ".join(summary["error_detail"]))
        self.assertNotIn("too short", " ".join(summary["error_detail"]))


class ScoreTimeoutTest(unittest.TestCase):
    """A scoring call that times out reading the response raises a bare
    TimeoutError (urllib doesn't wrap it in URLError). It must count as a
    failure for that posting, not abort the rest of the run."""

    def setUp(self):
        poller._score_timeouts = 0

    def tearDown(self):
        poller._score_timeouts = 0

    def test_timeout_is_a_per_posting_failure(self):
        jobs = [_gh(1), _gh(2)]
        with mock.patch.dict(poller.ADAPTERS, {"fake": _fake_adapter(jobs)}), \
             mock.patch.object(poller.urllib.request, "urlopen",
                               side_effect=TimeoutError("The read operation timed out")) as up, \
             mock.patch.object(poller, "_post_json", return_value={}):
            summary = poller.poll_target(
                _target(), backend="http://x", seen_keys=set(), dry_run=False,
                max_new=None, location_allowlist=["United States"],
                location_denylist=[])
        self.assertEqual(up.call_count, 2)  # second posting still attempted
        self.assertIn("timeout", " ".join(summary["error_detail"]))

    def test_timed_out_posting_is_not_resubmitted_in_the_same_run(self):
        # The same posting listed twice: after a timeout the backend may still
        # be scoring it, so the second occurrence must be skipped.
        jobs = [_gh(1), _gh(1)]
        with mock.patch.dict(poller.ADAPTERS, {"fake": _fake_adapter(jobs)}), \
             mock.patch.object(poller.urllib.request, "urlopen",
                               side_effect=TimeoutError("timed out")) as up, \
             mock.patch.object(poller, "_post_json", return_value={}):
            poller.poll_target(
                _target(), backend="http://x", seen_keys=set(), dry_run=False,
                max_new=None, location_allowlist=["United States"],
                location_denylist=[])
        self.assertEqual(up.call_count, 1)

    def test_submissions_stop_after_consecutive_timeouts(self):
        # Timed-out requests keep running in the backend; stop adding more.
        jobs = [_gh(i) for i in range(1, 6)]
        with mock.patch.dict(poller.ADAPTERS, {"fake": _fake_adapter(jobs)}), \
             mock.patch.object(poller.urllib.request, "urlopen",
                               side_effect=TimeoutError("timed out")) as up, \
             mock.patch.object(poller, "_post_json", return_value={}):
            summary = poller.poll_target(
                _target(), backend="http://x", seen_keys=set(), dry_run=False,
                max_new=None, location_allowlist=["United States"],
                location_denylist=[])
        self.assertEqual(up.call_count, poller.MAX_SCORE_TIMEOUTS)
        self.assertEqual(summary["errors"], 5)
        self.assertIn("not submitted", " ".join(summary["error_detail"]))
        self.assertEqual(poller._exit_code([summary]), poller.EXIT_SCORING_STOPPED)  # systemic, not per-posting

    def test_a_later_success_does_not_reset_the_bound(self):
        # timeout, success, timeout -> stop: the first abandoned call may
        # still be running, so a fast response is not proof of recovery.
        jobs = [_gh(i) for i in range(1, 6)]
        responses = iter([TimeoutError("t"), None, TimeoutError("t")])

        def fake_urlopen(req, timeout=None):
            r = next(responses)
            if isinstance(r, Exception):
                raise r
            return mock.MagicMock(__enter__=lambda s: io.BytesIO(b'{"fit_score": 80}'),
                                  __exit__=lambda *a: False)

        with mock.patch.dict(poller.ADAPTERS, {"fake": _fake_adapter(jobs)}), \
             mock.patch.object(poller.urllib.request, "urlopen", side_effect=fake_urlopen) as up, \
             mock.patch.object(poller, "_post_json", return_value={}):
            summary = poller.poll_target(
                _target(), backend="http://x", seen_keys=set(), dry_run=False,
                max_new=None, location_allowlist=["United States"],
                location_denylist=[])
        self.assertEqual(up.call_count, 3)
        self.assertEqual(summary["scored"], 1)
        self.assertTrue(summary.get("scoring_stopped"))

    def test_bound_reached_on_the_last_posting_still_exits_nonzero(self):
        jobs = [_gh(1), _gh(2)]  # both time out; nothing left to skip
        with mock.patch.dict(poller.ADAPTERS, {"fake": _fake_adapter(jobs)}), \
             mock.patch.object(poller.urllib.request, "urlopen",
                               side_effect=TimeoutError("t")), \
             mock.patch.object(poller, "_post_json", return_value={}):
            summary = poller.poll_target(
                _target(), backend="http://x", seen_keys=set(), dry_run=False,
                max_new=None, location_allowlist=["United States"],
                location_denylist=[])
        self.assertFalse(summary.get("scoring_stopped"))
        self.assertEqual(poller._exit_code([summary]), poller.EXIT_SCORING_STOPPED)

    def test_ordinary_per_posting_errors_still_exit_zero(self):
        self.assertEqual(poller._exit_code([{"errors": 3}]), 0)


if __name__ == "__main__":
    unittest.main()
