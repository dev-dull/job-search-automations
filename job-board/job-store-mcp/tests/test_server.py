"""Tool registration, annotations, the write cap and outcome merging.

Needs the MCP SDK (requirements.txt); skipped when it isn't installed. Uses a
fake job-store client, so nothing goes over the network.
"""

import asyncio
import contextlib
import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import mcp  # noqa: F401
except ImportError:  # pragma: no cover - depends on the environment
    mcp = None

import guard  # noqa: E402
from jobstore import JobStoreError  # noqa: E402

U = "https://boards.greenhouse.io/acme/jobs/1"
READS = {"search_inbox", "get_job", "get_score", "is_seen", "list_companies"}
WRITES = {"dismiss_job", "record_outcome", "mark_applied"}


class FakeClient:
    def __init__(self):
        self.calls = []
        self.job = {"id": 1, "title": "Role", "status": "discovered", "fit_score": 80, "referral": 1,
                    "callback": 0, "callback_at": None, "ghosted": 0, "rejected": 0,
                    "offer": 0, "notes": "met at a meetup", "analysis_json": "{...}",
                    "branch": "acme-20261219", "applied_at": "2026-12-19 10:00:00"}

    def list_jobs(self, **kw):
        self.calls.append(("list_jobs", kw))
        return [dict(self.job, analysis_json="big blob")]

    def get_job(self, job_id):
        if job_id != 1:
            raise JobStoreError("job-store 404: job not found", status=404)
        return dict(self.job)

    def get_score(self, url):
        return None

    seen_answer = {"seen": False, "row_url": None, "api": 2}

    def seen(self, url):
        return dict(self.seen_answer)

    def submit(self, **kw):
        self.calls.append(("submit", kw))
        return {"id": 42, "status": "ranked", "rank_score": 71.5, "fit_score": 80,
                "analysis": {"desirability_score": 65, "candidate_explanation": "fits",
                             "gate_failures": []}}

    def companies(self):
        return [{"id": 1, "name": "Acme", "deny_list": ["x"]}]

    def dismiss(self, job_id, expected_url):
        self.calls.append(("dismiss", job_id, expected_url))
        return {"id": job_id, "status": "closed"}

    def record_outcome(self, job_id, form, expected_url):
        if job_id != 1:
            raise JobStoreError("job-store 404: job not found", status=404)
        self.calls.append(("record_outcome", job_id, form, expected_url))
        return {"id": job_id, "status": "discovered"}

    def mark_applied(self, job_id, expected_url, branch=None):
        self.calls.append(("mark_applied", job_id, expected_url, branch))
        return {"id": job_id, "status": "applied"}


@unittest.skipIf(mcp is None, "MCP SDK not installed")
class ServerTest(unittest.TestCase):
    def setUp(self):
        import server
        self.server_mod = server
        self.client = FakeClient()
        self.limit = guard.SlidingWindow(2, 3600)
        self.srv = server.build_server(self.client, self.limit)

    def call(self, name, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = asyncio.run(self.srv.call_tool(name, args))
        audit = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        return result, audit

    def test_tools_and_annotations(self):
        tools = {t.name: t for t in asyncio.run(self.srv.list_tools())}
        self.assertEqual(set(tools), READS | WRITES | {"submit_posting"})
        sub = tools["submit_posting"].annotations
        self.assertEqual((sub.read_only_hint, sub.idempotent_hint, sub.open_world_hint),
                         (False, False, True))
        for name in READS:
            self.assertTrue(tools[name].annotations.read_only_hint, name)
            self.assertFalse(tools[name].annotations.destructive_hint, name)
        for name in WRITES:
            self.assertFalse(tools[name].annotations.read_only_hint, name)
            self.assertTrue(tools[name].annotations.destructive_hint, name)
            self.assertFalse(tools[name].annotations.idempotent_hint, name)
            self.assertIn("url", tools[name].input_schema["required"], name)

    def test_no_scoring_company_or_admin_tools(self):
        names = " ".join(t.name for t in asyncio.run(self.srv.list_tools()))
        for word in ("score_job", "force", "add_company", "cleanup", "rerank", "apply_to"):
            self.assertNotIn(word, names)

    def test_search_inbox_trims_rows_and_passes_filters(self):
        result, audit = self.call("search_inbox", {"gated": False, "since": "7d", "limit": 3})
        self.assertEqual(self.client.calls[0],
                         ("list_jobs", {"status": "open", "gated": False, "since": "7d", "limit": 3}))
        self.assertNotIn("big blob", json.dumps(result.structured_content))
        self.assertEqual(audit, [])  # reads are not audited as writes

    def test_writes_are_audited_and_capped(self):
        _, a1 = self.call("dismiss_job", {"job_id": 1, "url": U})
        _, a2 = self.call("mark_applied", {"job_id": 1, "url": U})
        self.assertTrue(a1[0]["ok"] and a2[0]["ok"])
        from mcp.server.mcpserver.exceptions import ToolError
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(ToolError) as ctx:
            asyncio.run(self.srv.call_tool("dismiss_job", {"job_id": 1, "url": U}))
        self.assertIn("Write limit", str(ctx.exception))
        record = json.loads(out.getvalue())
        self.assertFalse(record["ok"])
        self.assertEqual(record["detail"], "write cap reached")
        self.assertEqual([c[0] for c in self.client.calls], ["dismiss", "mark_applied"])

    def test_record_outcome_sends_only_the_given_fields(self):
        _, audit = self.call("record_outcome", {"job_id": 1, "url": U, "callback": True})
        self.assertEqual(self.client.calls[-1], ("record_outcome", 1, {"callback": "1"}, U))
        self.assertEqual(audit[0]["args"], {"job_id": 1, "url": U, "callback": True})

    def test_record_outcome_can_clear_a_flag(self):
        self.call("record_outcome", {"job_id": 1, "url": U, "referral": False})
        self.assertEqual(self.client.calls[-1][2], {"referral": "0"})

    def test_record_outcome_needs_a_field(self):
        from mcp.server.mcpserver.exceptions import ToolError
        with self.assertRaises(ToolError):
            asyncio.run(self.srv.call_tool("record_outcome", {"job_id": 1, "url": U}))

    def test_write_tools_require_the_url(self):
        from mcp.server.mcpserver.exceptions import ToolError
        for name in WRITES:
            for args in ({"job_id": 1, "offer": True},
                         {"job_id": 1, "url": "", "offer": True},
                         {"job_id": 1, "url": "   ", "offer": True},
                         # \S matches these, but str.strip() (the job-store's
                         # rule) removes them
                         {"job_id": 1, "url": "\x1c", "offer": True},
                         {"job_id": 1, "url": " \x1f\u2028 ", "offer": True}):
                with self.assertRaises(ToolError, msg=f"{name} {args}"):
                    asyncio.run(self.srv.call_tool(name, args))
        self.assertEqual(self.client.calls, [])

    def test_job_store_errors_become_tool_errors(self):
        from mcp.server.mcpserver.exceptions import ToolError
        with self.assertRaises(ToolError) as ctx:
            asyncio.run(self.srv.call_tool("get_job", {"job_id": 99}))
        self.assertIn("job not found", str(ctx.exception))

    def test_failed_write_is_audited(self):
        from mcp.server.mcpserver.exceptions import ToolError
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(ToolError):
            asyncio.run(self.srv.call_tool("record_outcome", {"job_id": 99, "url": U, "offer": True}))
        record = json.loads(out.getvalue())
        self.assertFalse(record["ok"])
        self.assertIn("job not found", record["detail"])

    def test_get_job_shows_application_branch_and_time(self):
        result, _ = self.call("get_job", {"job_id": 1})
        self.assertEqual(result.structured_content["branch"], "acme-20261219")
        self.assertEqual(result.structured_content["applied_at"], "2026-12-19 10:00:00")

    def test_get_score_unscored(self):
        result, _ = self.call("get_score", {"url": "https://example.com/j"})
        self.assertEqual(result.structured_content, {"scored": False, "url": "https://example.com/j"})


@unittest.skipIf(mcp is None, "MCP SDK not installed")
class SubmitPostingTest(unittest.TestCase):
    URL = "https://boards.greenhouse.io/acme/jobs/77"

    def build(self, per_day=2, writes_per_hour=20):
        import server
        self.client = FakeClient()
        self.writes = guard.SlidingWindow(writes_per_hour, 3600)
        self.srv = server.build_server(self.client, self.writes,
                                       submissions_per_day=per_day)

    def submit(self, **over):
        args = {"url": self.URL, **over}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                result = asyncio.run(self.srv.call_tool("submit_posting", args))
                err = None
            except Exception as e:  # ToolError
                result, err = None, e
        audit = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
        return result, err, audit

    def test_new_posting_is_submitted_without_force_or_scores(self):
        self.build()
        result, err, audit = self.submit()
        self.assertIsNone(err)
        kind, kw = self.client.calls[-1]
        self.assertEqual(kind, "submit")
        self.assertEqual(set(kw), {"url", "discovered_by"})   # the URL, nothing else
        self.assertEqual(kw["url"], self.URL)
        self.assertTrue(kw["discovered_by"].startswith("mcp:"))
        out = result.structured_content
        self.assertEqual((out["id"], out["spent"], out["submissions_left"]), (42, True, 1))
        # the board's own reasoning comes back for the client to compare
        self.assertEqual((out["fit_score"], out["desirability_score"],
                          out["candidate_explanation"], out["gate_failures"]),
                         (80, 65, "fits", []))
        self.assertEqual(audit[0]["event"], "submit")
        self.assertEqual(audit[0]["args"], {"url": self.URL})

    def test_the_tool_takes_only_a_url(self):
        self.build()
        tools = {t.name: t for t in asyncio.run(self.srv.list_tools())}
        self.assertEqual(set(tools["submit_posting"].input_schema["properties"]), {"url"})

    def test_payload_never_carries_text_force_or_a_score(self):
        from jobstore import _submit_payload
        p = _submit_payload("u", "mcp:x")
        self.assertEqual(p, {"url": "u", "discovered_by": "mcp:x", "strict": True})

    def test_known_scored_posting_is_free(self):
        self.build()
        FakeClient.seen_answer = {"seen": True, "id": 1, "scored": True, "row_url": None, "api": 2}
        try:
            result, err, audit = self.submit()
        finally:
            FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
        self.assertIsNone(err)
        out = result.structured_content
        self.assertEqual((out["cached"], out["spent"], out["submissions_left"]), (True, False, 2))
        self.assertFalse(any(c[0] == "submit" for c in self.client.calls))
        self.assertTrue(audit[0]["cached"])

    def test_known_but_unscored_posting_is_scored(self):
        self.build()
        FakeClient.seen_answer = {"seen": True, "id": 1, "scored": False, "row_url": None, "api": 2}
        try:
            result, err, _ = self.submit()
        finally:
            FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
        self.assertIsNone(err)
        self.assertTrue(any(c[0] == "submit" for c in self.client.calls))

    def test_ambiguous_or_foreign_key_is_refused(self):
        self.build()
        for answer in ({"seen": True, "id": None, "row_url": None, "api": 2},
                       {"seen": True, "id": 3, "ambiguous": True, "candidates": [3, 4],
                        "row_url": "u", "api": 2}):
            FakeClient.seen_answer = answer
            try:
                _, err, audit = self.submit()
            finally:
                FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
            self.assertIn("different posting", str(err))
            self.assertFalse(audit[0]["ok"])
        self.assertFalse(any(c[0] == "submit" for c in self.client.calls))

    def test_cap_counts_paid_calls(self):
        self.build(per_day=2)
        self.assertIsNone(self.submit()[1])
        self.assertIsNone(self.submit()[1])
        _, err, audit = self.submit()
        self.assertIn("cap reached", str(err))
        self.assertEqual(audit[0]["submissions_left"], 0)
        self.assertEqual(sum(c[0] == "submit" for c in self.client.calls), 2)

    def test_minus_one_is_uncapped(self):
        self.build(per_day=-1)
        for _ in range(15):
            result, err, _ = self.submit()
            self.assertIsNone(err)
        self.assertIsNone(result.structured_content["submissions_left"])

    def test_cached_row_must_still_be_the_checked_posting(self):
        self.build()
        FakeClient.seen_answer = {"seen": True, "id": 1, "scored": True, "api": 2,
                                  "row_url": "https://boards.greenhouse.io/acme/jobs/1"}
        try:
            # FakeClient.get_job's row has no url, i.e. not the checked row
            _, err, audit = self.submit()
        finally:
            FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
        self.assertIn("changed while", str(err))
        self.assertFalse(audit[0]["ok"])

    def test_cached_row_must_still_hold_a_score(self):
        # Cleanup can delete the scored row and an unscored copy of the same
        # URL take its id: that isn't a stored verdict.
        self.build()
        FakeClient.seen_answer = {"seen": True, "id": 1, "scored": True, "row_url": None, "api": 2}
        self.client.job = dict(self.client.job, fit_score=None)
        try:
            _, err, audit = self.submit()
        finally:
            FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
        self.assertIn("changed while", str(err))
        self.assertFalse(audit[0]["ok"])

    def test_preflight_failures_are_audited_and_free(self):
        self.build()
        def broken(url):
            raise JobStoreError("job-store unreachable: down")
        self.client.seen = broken
        _, err, audit = self.submit()
        self.assertIn("nothing was submitted", str(err))
        self.assertEqual((audit[0]["event"], audit[0]["ok"], audit[0]["submissions_left"]),
                         ("submit", False, 2))

    def test_unanswered_submission_holds_the_posting_back(self):
        self.build()
        def lost(**kw):
            self.client.calls.append(("submit", kw))
            raise JobStoreError("no complete answer from the job-store (TimeoutError)")
        self.client.submit = lost
        _, err1, _ = self.submit()
        _, err2, audit = self.submit()
        self.assertIn("no complete answer", str(err1))
        self.assertIn("may still be scoring", str(err2))
        self.assertEqual(sum(c[0] == "submit" for c in self.client.calls), 1)
        self.assertEqual(audit[0]["submissions_left"], 1)  # the lost one still counts
        # once it shows up as stored, the same posting is returned, not refused
        FakeClient.seen_answer = {"seen": True, "id": 1, "scored": True, "row_url": None, "api": 2}
        try:
            result, err3, _ = self.submit()
        finally:
            FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
        self.assertIsNone(err3)
        self.assertTrue(result.structured_content["cached"])

    def test_a_cached_answer_from_the_post_is_refunded(self):
        self.build()
        self.client.submit = lambda **kw: {"id": 5, "status": "ranked", "cached": True}
        result, err, _ = self.submit()
        self.assertIsNone(err)
        self.assertEqual((result.structured_content["spent"],
                          result.structured_content["submissions_left"]), (False, 2))

    def test_a_409_from_the_job_store_is_refunded(self):
        self.build()
        def busy(**kw):
            raise JobStoreError("job-store 409: this posting is being scored right now",
                                status=409, payload={"in_flight": True, "scored": False})
        self.client.submit = busy
        _, err, audit = self.submit()
        self.assertIn("being scored", str(err))
        self.assertEqual(audit[0]["submissions_left"], 2)

    def test_a_409_after_scoring_keeps_its_slot(self):
        self.build()
        def late_conflict(**kw):
            raise JobStoreError("job-store 409: shares dedupe key", status=409,
                                payload={"scored": True})
        self.client.submit = late_conflict
        _, _, audit = self.submit()
        self.assertEqual(audit[0]["submissions_left"], 1)
        self.client.submit = lambda **kw: (_ for _ in ()).throw(
            JobStoreError("job-store 409: ?", status=409))     # says nothing: keep it
        _, _, audit = self.submit(url="https://boards.greenhouse.io/acme/jobs/78")
        self.assertEqual(audit[0]["submissions_left"], 0)

    def test_submissions_share_the_hourly_write_cap(self):
        self.build(per_day=-1, writes_per_hour=1)
        self.assertIsNone(self.submit()[1])
        _, err, _ = self.submit(url="https://boards.greenhouse.io/acme/jobs/79")
        self.assertIn("write limit", str(err))
        self.assertEqual(sum(c[0] == "submit" for c in self.client.calls), 1)

    def test_a_422_marked_unscored_gives_both_slots_back(self):
        self.build(per_day=1, writes_per_hour=1)
        def wrapper(**kw):
            raise JobStoreError("job-store 422: submit the posting's own ATS URL",
                                status=422, payload={"scored": False})
        self.client.submit = wrapper
        self.submit()
        self.assertEqual(self.writes.remaining(), 1)
        _, _, audit = self.submit()
        self.assertEqual(audit[0]["submissions_left"], 1)

    def test_any_answer_marked_unscored_is_refunded(self):
        # 422 gone, 429 busy, 502 the ATS didn't answer: the job-store says
        # nothing was scored, so nothing was spent.
        for status, msg in ((422, "the posting isn't listed any more"),
                            (429, "busy scoring other postings"),
                            (502, "couldn't read the listing from the ATS")):
            self.build(per_day=1, writes_per_hour=1)
            def refused(**kw):
                raise JobStoreError(f"job-store {status}: {msg}", status=status,
                                    payload={"scored": False})
            self.client.submit = refused
            _, err, audit = self.submit()
            self.assertIn(msg, str(err))
            self.assertEqual((audit[0]["submissions_left"], self.writes.remaining()), (1, 1))

    def test_a_failed_ats_fetch_keeps_the_hourly_slot(self):
        # The daily (paid) slot comes back, but the ATS was asked, so the
        # hourly write slot stays used: failed fetches are bounded per hour.
        self.build(per_day=1, writes_per_hour=2)
        def unreachable(**kw):
            raise JobStoreError("job-store 502: couldn't read the listing", status=502,
                                payload={"scored": False, "fetched": True})
        self.client.submit = unreachable
        _, _, audit = self.submit()
        self.assertEqual((audit[0]["submissions_left"], self.writes.remaining()), (1, 1))

    def test_a_cached_answer_carries_the_boards_reasoning(self):
        self.build()
        FakeClient.seen_answer = {"seen": True, "id": 1, "scored": True, "row_url": None, "api": 2}
        self.client.job = dict(self.client.job, analysis_json=json.dumps(
            {"candidate_strengths": ["Go"], "candidate_deficiencies": ["Rust"],
             "gate_failures": [], "desirability_score": 60}))
        try:
            result, err, _ = self.submit()
        finally:
            FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
        self.assertIsNone(err)
        out = result.structured_content
        self.assertEqual((out["candidate_strengths"], out["candidate_deficiencies"],
                          out["desirability_score"]), (["Go"], ["Rust"], 60))

    def test_a_cached_legacy_analysis_keeps_its_reasoning(self):
        self.build()
        FakeClient.seen_answer = {"seen": True, "id": 1, "scored": True, "row_url": None, "api": 2}
        self.client.job = dict(self.client.job, analysis_json=json.dumps(
            {"summary": "old-style summary", "strengths": ["Go"], "gaps": ["Rust"]}))
        try:
            result, _, _ = self.submit()
        finally:
            FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
        out = result.structured_content
        self.assertEqual((out["summary"], out["strengths"], out["gaps"]),
                         ("old-style summary", ["Go"], ["Rust"]))

    def test_a_502_that_doesnt_say_keeps_its_slot(self):
        # "scoring failed" may have been billed: keep the slot.
        self.build(per_day=2)
        def failed(**kw):
            raise JobStoreError("job-store 502: scoring failed: boom", status=502)
        self.client.submit = failed
        _, _, audit = self.submit()
        self.assertEqual(audit[0]["submissions_left"], 1)

    def test_a_free_submission_refunds_its_own_write_slot(self):
        # A dismiss lands while the submission is waiting on the job-store;
        # the submission then turns out free and must give back its own slot.
        self.build(per_day=-1, writes_per_hour=2)
        def cached_after_a_dismiss(**kw):
            asyncio.run(self.srv.call_tool("dismiss_job", {"job_id": 1, "url": U}))
            return {"id": 5, "status": "ranked", "cached": True}
        self.client.submit = cached_after_a_dismiss
        self.submit()
        self.assertEqual(self.writes.remaining(), 1)            # the dismiss still counts
        self.assertEqual([c[0] for c in self.client.calls], ["dismiss"])

    def test_url_host_and_lengths_are_checked(self):
        self.build()
        for over in ({"url": "https://:443/jobs/1"}, {"url": "https://acme.example:99999/j"},
                     {"url": "https://bad host/jobs/77"}, {"url": "https://bad_host.example/j"},
                     {"url": "https://acme.example/" + "a" * 2100}, {"url": "   "}):
            _, err, _ = self.submit(**over)
            self.assertIsNotNone(err, over)
        self.assertEqual(self.client.calls, [])

    def test_submissions_run_one_at_a_time(self):
        import threading, time as _t
        self.build(per_day=-1)
        state = {"now": 0, "max": 0}
        lock = threading.Lock()
        def slow(**kw):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            _t.sleep(0.05)
            with lock:
                state["now"] -= 1
            return {"id": 1, "status": "ranked"}
        self.client.submit = slow
        async def many():
            return await asyncio.gather(*[
                self.srv.call_tool("submit_posting", {
                    "url": f"https://boards.greenhouse.io/acme/jobs/{i}"}) for i in range(4)])
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(many())
        self.assertEqual(state["max"], 1)

    def test_old_job_store_gets_no_submissions(self):
        self.build()
        for answer in ({"seen": False},                       # pre-#98 job-store
                       {"seen": False, "row_url": None}):     # no api level
            FakeClient.seen_answer = answer
            try:
                _, err, _ = self.submit()
            finally:
                FakeClient.seen_answer = {"seen": False, "row_url": None, "api": 2}
            self.assertIn("too old", str(err))
        self.assertFalse(any(c[0] == "submit" for c in self.client.calls))

    def test_zero_removes_the_tool(self):
        self.build(per_day=0)
        names = {t.name for t in asyncio.run(self.srv.list_tools())}
        self.assertNotIn("submit_posting", names)

    def test_validation_before_any_spend(self):
        self.build()
        for over, words in (({"url": "ftp://x/y"}, "http(s)"),
                            ({"url": "not a url"}, "http(s)")):
            _, err, _ = self.submit(**over)
            self.assertIn(words, str(err), over)
        self.assertEqual(self.client.calls, [])


if __name__ == "__main__":
    unittest.main()
