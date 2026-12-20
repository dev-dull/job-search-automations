"""Auth middleware, the failed-attempt breaker, the write window and settings.

Runs without the MCP SDK: guard.py is plain Python plus ASGI.
"""

import asyncio
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import guard  # noqa: E402

TOKEN = "t" * 40


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _call(app, *, path="/mcp", headers=()):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": path,
             "headers": [(k.encode(), v.encode()) for k, v in headers],
             "client": ("10.0.0.1", 1234)}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


class MiddlewareTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.breaker = guard.SlidingWindow(3, 60, clock=self.clock)
        self.app = guard.BearerAuthMiddleware(_ok_app, token=TOKEN, breaker=self.breaker)

    def status(self, **kw):
        return _call(self.app, **kw)

    def test_good_token(self):
        self.assertEqual(self.status(headers=[("authorization", f"Bearer {TOKEN}")]), 200)
        self.assertEqual(self.status(headers=[("Authorization", f"bearer {TOKEN}")]), 200)

    def test_missing_wrong_or_malformed_token(self):
        for headers in ([], [("authorization", "Bearer nope")],
                        [("authorization", TOKEN)],                 # no scheme
                        [("authorization", f"Basic {TOKEN}")],
                        [("authorization", f"Bearer {TOKEN}x")]):
            self.breaker = guard.SlidingWindow(100, 60, clock=self.clock)
            self.app.breaker = self.breaker
            self.assertEqual(self.status(headers=headers), 401, headers)

    def test_two_authorization_headers_are_refused(self):
        self.assertEqual(self.status(headers=[("authorization", f"Bearer {TOKEN}"),
                                              ("authorization", "Bearer other")]), 401)

    def test_token_in_url_is_not_accepted(self):
        self.assertEqual(self.status(path=f"/mcp/{TOKEN}"), 401)

    def test_breaker_blocks_everyone_until_the_window_rolls(self):
        for _ in range(3):
            self.assertEqual(self.status(), 401)
        self.assertEqual(self.status(headers=[("authorization", f"Bearer {TOKEN}")]), 429)
        self.assertEqual(self.status(path="/healthz"), 200)  # probes keep working
        self.clock.now += 61
        self.assertEqual(self.status(headers=[("authorization", f"Bearer {TOKEN}")]), 200)

    def test_successes_do_not_count_toward_the_breaker(self):
        for _ in range(10):
            self.assertEqual(self.status(headers=[("authorization", f"Bearer {TOKEN}")]), 200)
        self.assertFalse(self.breaker.full())

    def test_healthz_is_open(self):
        self.assertEqual(self.status(path="/healthz"), 200)


class SlidingWindowTest(unittest.TestCase):
    def test_remaining(self):
        clock = FakeClock()
        w = guard.SlidingWindow(3, 60, clock=clock)
        w.try_add()
        self.assertEqual(w.remaining(), 2)
        clock.now += 60
        self.assertEqual(w.remaining(), 3)

    def test_refund_gives_back_that_reservation_only(self):
        clock = FakeClock()
        w = guard.SlidingWindow(2, 60, clock=clock)
        mine = w.reserve()                 # t=1000: a submission starts
        clock.now += 30
        w.reserve()                        # t=1030: a concurrent dismiss
        self.assertIsNone(w.reserve())
        w.refund(mine)                     # the submission turns out free
        # The dismiss's slot (t=1030) is still held, so at t=1061 it's still
        # in the window: had refund() dropped the newest event instead, the
        # surviving t=1000 event would have aged out and let a third write in.
        clock.now = 1061
        self.assertEqual(w.remaining(), 1)
        self.assertIsNotNone(w.reserve())
        self.assertIsNone(w.reserve())

    def test_refunding_an_aged_out_token_is_harmless(self):
        clock = FakeClock()
        w = guard.SlidingWindow(1, 60, clock=clock)
        t = w.reserve()
        clock.now += 61
        w.refund(t)
        self.assertEqual(w.remaining(), 1)

    def test_try_add_caps_and_recovers(self):
        clock = FakeClock()
        w = guard.SlidingWindow(2, 3600, clock=clock)
        self.assertTrue(w.try_add())
        self.assertTrue(w.try_add())
        self.assertFalse(w.try_add())
        clock.now += 3600
        self.assertTrue(w.try_add())


class SettingsTest(unittest.TestCase):
    def test_refuses_short_or_missing_token(self):
        for env in ({}, {"MCP_TOKEN": "short", "JOB_STORE_URL": "http://x"}):
            with self.assertRaises(SystemExit):
                guard.Settings.from_env(env)

    def test_refuses_missing_url(self):
        with self.assertRaises(SystemExit):
            guard.Settings.from_env({"MCP_TOKEN": TOKEN})

    def test_parses_values(self):
        s = guard.Settings.from_env({
            "MCP_TOKEN": TOKEN, "JOB_STORE_URL": "http://job-store:5000",
            "MCP_MAX_WRITES_PER_HOUR": "5",
            "MCP_ALLOWED_HOSTS": "mcp.example:*, job-store-mcp:8080"})
        self.assertEqual(s.max_writes_per_hour, 5)
        self.assertEqual(s.allowed_hosts, ("mcp.example:*", "job-store-mcp:8080"))
        self.assertEqual(s.allowed_origins, ())

    def test_submission_cap_values(self):
        base = {"MCP_TOKEN": TOKEN, "JOB_STORE_URL": "http://x"}
        self.assertEqual(guard.Settings.from_env(base).max_submissions_per_day, 10)
        for raw, want in (("-1", -1), ("0", 0), ("25", 25)):
            s = guard.Settings.from_env({**base, "MCP_MAX_SUBMISSIONS_PER_DAY": raw})
            self.assertEqual(s.max_submissions_per_day, want)
        for raw in ("-2", "many"):
            with self.assertRaises(SystemExit):
                guard.Settings.from_env({**base, "MCP_MAX_SUBMISSIONS_PER_DAY": raw})

    def test_rejects_bad_numbers(self):
        for value in ("0", "-1", "lots"):
            with self.assertRaises(SystemExit):
                guard.Settings.from_env({"MCP_TOKEN": TOKEN, "JOB_STORE_URL": "http://x",
                                         "MCP_MAX_WRITES_PER_HOUR": value})


class AuditTest(unittest.TestCase):
    def test_one_json_line_without_secrets(self):
        out = io.StringIO()
        guard.audit("dismiss_job", {"job_id": 3}, ok=True, client="hermes/1.0", stream=out)
        line = out.getvalue()
        self.assertEqual(line.count("\n"), 1)
        record = json.loads(line)
        self.assertEqual(record["tool"], "dismiss_job")
        self.assertEqual(record["args"], {"job_id": 3})
        self.assertTrue(record["ok"])
        self.assertEqual(record["client"], "hermes/1.0")


if __name__ == "__main__":
    unittest.main()
