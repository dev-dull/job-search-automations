"""fetch_posting: one posting read from its ATS by URL (strict submissions).

No network: urllib.request.urlopen is replaced by a fake that serves canned
bodies or raises HTTP errors. The shapes mirror the public APIs as checked
against live postings when this was written.
"""

import contextlib
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import adapters  # noqa: E402
from adapters import _posting, workday  # noqa: E402
from urls import compute_dedupe_key  # noqa: E402

def _net(urlopen):
    """Serve every request from `urlopen`: the plain urlopen and the Workday
    page's own (same-host-redirect) opener."""
    stack = contextlib.ExitStack()
    stack.enter_context(mock.patch("urllib.request.urlopen", urlopen))
    stack.enter_context(mock.patch.object(workday, "_open_page", urlopen))
    return stack


UUID = "1234abcd-1111-2222-3333-444455556666"


class _Resp(io.BytesIO):
    url = None

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _serve(body=None, status=None, error_body=b""):
    """A fake urlopen: records requested URLs; returns `body` (JSON-encoded
    unless it's a str) or raises an HTTPError with `status`."""
    seen = []

    def urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        seen.append(url)
        if status is not None:
            raise urllib.error.HTTPError(url, status, "err", {}, io.BytesIO(error_body))
        raw = body if isinstance(body, str) else json.dumps(body)
        resp = _Resp(raw.encode())
        resp.url = url
        return resp
    return urlopen, seen


def _fetch(url, **serve):
    urlopen, seen = _serve(**serve)
    with _net(urlopen), \
            mock.patch.object(workday, "_space_out", lambda host: None), \
            mock.patch.object(_posting, "MIN_INTERVAL_SEC", 0):
        return adapters.fetch_posting(url, compute_dedupe_key(url)), seen


class PacingTest(unittest.TestCase):
    def test_back_to_back_fetches_to_one_host_are_spaced(self):
        clock = {"t": 100.0}
        slept = []
        def sleep(sec):
            slept.append(round(sec, 3))
            clock["t"] += sec
        now = lambda: clock["t"]
        _posting._last_request.clear()
        _posting.pace("https://api.example-ats.com/a", _sleep=sleep, _now=now)
        clock["t"] += 0.25
        _posting.pace("https://api.example-ats.com/b", _sleep=sleep, _now=now)
        _posting.pace("https://other.example-ats.com/c", _sleep=sleep, _now=now)
        self.assertEqual(slept, [0.75])   # same host waited; another host didn't

    def test_every_fetcher_paces_its_request_host(self):
        paced = []
        with mock.patch.object(_posting, "pace", paced.append):
            for url, body in (
                    ("https://job-boards.greenhouse.io/acme/jobs/1", {"id": 1, "content": "x"}),
                    (f"https://jobs.lever.co/acme/{UUID}", {"id": UUID}),
                    (f"https://jobs.ashbyhq.com/acme/{UUID}", {"jobs": [{"id": UUID}]}),
                    (f"https://ats.rippling.com/acme/jobs/{UUID}", "<html></html>"),
                    ("https://careers-acme.icims.com/jobs/1/x/job", "<html></html>"),
                    ("https://acme.wd5.myworkdayjobs.com/External/job/Remote/SRE_R1",
                     "<html></html>")):
                urlopen, _ = _serve(body=body)
                with _net(urlopen):
                    try:
                        adapters.fetch_posting(url, compute_dedupe_key(url))
                    except ValueError:
                        pass   # the page fixtures carry no posting data
        hosts = [u.split("/")[2] for u in paced]
        self.assertEqual(hosts, ["boards-api.greenhouse.io", "api.lever.co",
                                 "api.ashbyhq.com", "ats.rippling.com",
                                 "careers-acme.icims.com",
                                 # Workday: the page, then (no JobPosting) CXS
                                 "acme.wd5.myworkdayjobs.com", "acme.wd5.myworkdayjobs.com"])

    def test_a_refusal_holds_off_its_host(self):
        clock = {"t": 100.0}
        now = lambda: clock["t"]
        _posting._cooldown_until.clear()
        self.addCleanup(_posting._cooldown_until.clear)
        err = urllib.error.HTTPError("https://api.example-ats.com/x", 429, "Too Many Requests",
                                     {"Retry-After": "90"}, None)
        self.assertEqual(_posting.note_refusal(err, _now=now), ("api.example-ats.com", 90))
        clock["t"] += 30
        with self.assertRaises(_posting.CoolingDown) as cm:
            _posting.pace("https://api.example-ats.com/y", _sleep=lambda s: None, _now=now)
        self.assertEqual(cm.exception.retry_after, 60)
        _posting.pace("https://other.example-ats.com/z", _sleep=lambda s: None, _now=now)
        clock["t"] += 61
        _posting.pace("https://api.example-ats.com/y", _sleep=lambda s: None, _now=now)

    def test_retry_after_is_bounded_and_other_errors_are_not_refusals(self):
        def err(code, retry_after=None):
            hdrs = {"Retry-After": retry_after} if retry_after else {}
            return urllib.error.HTTPError("https://h.example.com/", code, "x", hdrs, None)
        self.addCleanup(_posting._cooldown_until.clear)
        self.assertEqual(_posting.note_refusal(err(429, "1"))[1], 60)
        self.assertEqual(_posting.note_refusal(err(429, "999999"))[1], 24 * 3600)
        self.assertEqual(_posting.note_refusal(err(429, "soon"))[1], _posting.REFUSAL_COOLDOWN_SEC)
        # Non-ASCII digits and digit strings past int()'s length limit fall
        # back to the default instead of raising before the cooldown is set.
        self.assertEqual(_posting.note_refusal(err(429, "\u00b2"))[1], _posting.REFUSAL_COOLDOWN_SEC)
        self.assertEqual(_posting.note_refusal(err(429, "9" * 5000))[1], _posting.REFUSAL_COOLDOWN_SEC)
        self.assertEqual(_posting.note_refusal(err(403))[1], _posting.REFUSAL_COOLDOWN_SEC)
        # After a redirect, the host that was asked is held off as well as
        # the one that answered.
        _posting._cooldown_until.clear()
        moved = urllib.error.HTTPError("https://elsewhere.example.com/", 429, "x", {}, None)
        _posting.note_refusal(moved, "https://asked.example.com/job/1")
        self.assertEqual(set(_posting._cooldown_until), {"elsewhere.example.com", "asked.example.com"})
        for other in (err(500), err(404), TimeoutError("t"), ValueError("v")):
            self.assertIsNone(_posting.note_refusal(other))


class GreenhouseTest(unittest.TestCase):
    URL = "https://job-boards.greenhouse.io/acme/jobs/555"

    def test_reads_the_per_job_api_and_unescapes_content(self):
        job = {"id": 555, "title": "Platform Engineer", "company_name": "Acme",
               "content": "&lt;p&gt;Build &amp;amp; run things&lt;/p&gt;",
               "first_published": "2026-12-01T10:00:00-05:00",
               "location": {"name": "Remote"}}
        out, seen = _fetch(self.URL, body=job)
        self.assertEqual(seen, ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/555"])
        self.assertEqual(out["description"], "Build & run things")
        self.assertEqual((out["title"], out["company"], out["posted_at"], out["location"]),
                         ("Platform Engineer", "Acme", "2026-12-01", "Remote"))

    def test_404_is_gone(self):
        with self.assertRaises(adapters.PostingGone):
            _fetch(self.URL, status=404)

    def test_eu_404_is_not_proof(self):
        url = "https://job-boards.eu.greenhouse.io/acme/jobs/555"
        with self.assertRaises(urllib.error.HTTPError):
            _fetch(url, status=404)

    def test_refusals_are_not_gone(self):
        for code in (403, 429, 500):
            with self.assertRaises(urllib.error.HTTPError):
                _fetch(self.URL, status=code)

    def test_an_embed_url_names_no_board(self):
        with self.assertRaises(adapters.NotAPostingURL):
            _fetch("https://boards.greenhouse.io/embed/job_app?token=555", body={})


class LeverTest(unittest.TestCase):
    URL = f"https://jobs.lever.co/acme/{UUID}"

    def test_includes_the_lists(self):
        job = {"id": UUID, "text": "SRE", "createdAt": 1764547200000,
               "descriptionPlain": "Intro.", "descriptionBodyPlain": "Body.",
               "lists": [{"text": "Requirements",
                          "content": "<li>Go &amp; Python</li><li>Kubernetes</li>"}],
               "additionalPlain": "Benefits.",
               "categories": {"location": "Remote"}}
        out, seen = _fetch(self.URL, body=job)
        self.assertEqual(seen, [f"https://api.lever.co/v0/postings/acme/{UUID}"])
        self.assertEqual(out["description"],
                         "Intro.\n\nBody.\n\nRequirements\n- Go & Python\n- Kubernetes\n\nBenefits.")
        self.assertEqual((out["title"], out["posted_at"], out["location"]),
                         ("SRE", "2025-12-01", "Remote"))

    def test_another_postings_answer_is_refused(self):
        with self.assertRaises(ValueError):
            _fetch(self.URL, body={"id": "ffffffff-1111-2222-3333-444455556666", "text": "X"})

    def test_404_is_gone(self):
        with self.assertRaises(adapters.PostingGone):
            _fetch(self.URL, status=404)


class AshbyTest(unittest.TestCase):
    URL = f"https://jobs.ashbyhq.com/acme/{UUID}"

    def _board(self, *jobs):
        return {"apiVersion": "1", "jobs": list(jobs)}

    def test_picks_the_posting_by_full_uuid(self):
        other = {"id": "1234abcd-9999-8888-7777-666655554444", "title": "Wrong one",
                 "descriptionPlain": "no"}
        mine = {"id": UUID, "title": "Data Engineer", "descriptionPlain": "Yes.",
                "publishedAt": "2026-11-30T00:00:00Z", "location": "Remote - US",
                "secondaryLocations": [{"location": "Toronto", "address": {}}, "Dublin"]}
        out, seen = _fetch(self.URL, body=self._board(other, mine))
        self.assertEqual(seen, ["https://api.ashbyhq.com/posting-api/job-board/acme"])
        self.assertEqual((out["title"], out["description"], out["posted_at"], out["location"]),
                         ("Data Engineer", "Yes.", "2026-11-30", "Remote - US, Toronto, Dublin"))

    def test_not_on_the_board_is_gone(self):
        with self.assertRaises(adapters.PostingGone):
            _fetch(self.URL, body=self._board({"id": "1234abcd-9999-8888-7777-666655554444"}))

    def test_an_empty_board_is_not_proof(self):
        with self.assertRaises(ValueError) as cm:
            _fetch(self.URL, body=self._board())
        self.assertNotIsInstance(cm.exception, adapters.PostingGone)

    def test_reports_the_uuid_it_fetched(self):
        out, _ = _fetch(self.URL, body=self._board({"id": UUID, "title": "T",
                                                    "descriptionPlain": "x"}))
        self.assertEqual(out["identity"], UUID)

    def test_unexpected_board_is_an_error(self):
        with self.assertRaises(ValueError) as cm:
            _fetch(self.URL, body={"error": "nope"})
        self.assertNotIsInstance(cm.exception, adapters.PostingGone)


class WorkdayTest(unittest.TestCase):
    URL = "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/SRE_R123"

    LD = {"@context": "http://schema.org", "@type": "JobPosting",
          "title": "Senior SRE", "description": "We\u2019re looking for an SRE. " * 10,
          "datePosted": "2026-12-04", "employmentType": "FULL_TIME",
          "jobLocation": {"@type": "Place", "address": {
              "addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}},
          "hiringOrganization": {"name": "US00 Acme Inc"}}

    def _page(self, ld=None):
        return (f'<html><head><script type="application/ld+json">{json.dumps(ld or self.LD)}'
                '</script></head><body>...</body></html>')

    def test_reads_the_public_page_first(self):
        out, seen = _fetch(self.URL, body=self._page())
        self.assertEqual(seen, [self.URL])   # one request, no CXS call
        self.assertEqual((out["title"], out["company"], out["posted_at"], out["location"]),
                         ("Senior SRE", None, "2026-12-04", "Austin, TX, US"))
        self.assertTrue(out["description"].startswith("We\u2019re looking for an SRE."))

    def test_page_without_job_posting_falls_back_to_the_detail_endpoint(self):
        detail = {"jobPostingInfo": {"title": "SRE", "jobDescription": "<p>Run it.</p>",
                                     "startDate": "2026-12-02", "location": "Remote"},
                  "hiringOrganization": {"name": "Acme"}}
        # The fake serves the same body to both requests: JSON has no ld+json block.
        out, seen = _fetch(self.URL, body=detail)
        self.assertEqual(seen, [self.URL, "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/job/Remote/SRE_R123"])
        self.assertEqual((out["title"], out["description"], out["company"], out["posted_at"]),
                         ("SRE", "Run it.", None, "2026-12-02"))   # entity name isn't used

    def test_rate_limited_page_is_not_routed_around(self):
        for status, body in ((429, b"<html>slow down</html>"), (403, b"<html>blocked</html>")):
            urlopen, seen = _serve(status=status, error_body=body)
            with _net(urlopen), \
                    mock.patch.object(_posting, "MIN_INTERVAL_SEC", 0):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    adapters.fetch_posting(self.URL, compute_dedupe_key(self.URL))
            cm.exception.close()
            self.assertEqual(seen, [self.URL])   # never the CXS endpoint after a refusal

    def test_removed_is_gone_but_rate_limit_is_not(self):
        with self.assertRaises(adapters.PostingGone):
            _fetch(self.URL, status=403, error_body=b'{"errorCode": "S22"}')
        with self.assertRaises(urllib.error.HTTPError):
            _fetch(self.URL, status=403, error_body=b"<html>blocked</html>")
        with self.assertRaises(urllib.error.HTTPError):
            _fetch(self.URL, status=429)

    def test_a_site_url_is_not_a_posting(self):
        with self.assertRaises(adapters.NotAPostingURL):
            adapters.workday.fetch_posting("https://acme.wd5.myworkdayjobs.com/External")


class PageAdaptersTest(unittest.TestCase):
    RIPPLING = f"https://ats.rippling.com/acme/jobs/{UUID}"
    ICIMS = "https://careers-acme.icims.com/jobs/4321/sre/job"

    def test_rippling_page(self):
        data = {"props": {"pageProps": {"apiData": {"jobPost": {
            "name": "SRE", "createdOn": "2026-12-03T00:00:00Z",
            "description": {"role": "<p>Role.</p>", "company": "<p>Co.</p>"},
            "workLocation": {"label": "Remote"}}}}}}
        page = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
        out, _ = _fetch(self.RIPPLING, body=page)
        self.assertEqual((out["title"], out["description"], out["posted_at"], out["location"]),
                         ("SRE", "Role.\n\nCo.", "2026-12-03", "Remote"))

    def test_rippling_page_without_data_is_not_gone(self):
        with self.assertRaises(ValueError) as cm:
            _fetch(self.RIPPLING, body="<html>checking your browser</html>")
        self.assertNotIsInstance(cm.exception, adapters.PostingGone)
        with self.assertRaises(adapters.PostingGone):
            _fetch(self.RIPPLING, status=404)

    def test_icims_page(self):
        ld = {"@type": "JobPosting", "title": "SRE &amp; Ops", "datePosted": "2026-12-04",
              "description": "<p>Keep it up.</p>", "hiringOrganization": {"name": "Acme"}}
        page = f'<script type="application/ld+json">{json.dumps(ld)}</script>'
        out, seen = _fetch(self.ICIMS, body=page)
        self.assertEqual(seen, [self.ICIMS + "?in_iframe=1"])
        self.assertEqual((out["title"], out["description"], out["company"], out["posted_at"]),
                         ("SRE & Ops", "Keep it up.", "Acme", "2026-12-04"))
        with self.assertRaises(adapters.PostingGone):
            _fetch(self.ICIMS, status=410)

    def test_unfetchable_platforms(self):
        self.assertFalse(adapters.can_fetch("taleo:acme:1"))
        self.assertFalse(adapters.can_fetch("linkedin:1"))
        self.assertFalse(adapters.can_fetch("https://acme.example/jobs/1"))
        with self.assertRaises(adapters.NotAPostingURL):
            adapters.fetch_posting("https://www.linkedin.com/jobs/view/1", "linkedin:1")


if __name__ == "__main__":
    unittest.main()
