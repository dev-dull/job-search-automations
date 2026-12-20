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
        self.job = {"id": 1, "title": "Role", "status": "discovered", "referral": 1,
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

    def seen(self, url):
        return {"seen": False}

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
        self.assertEqual(set(tools), READS | WRITES)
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
        for word in ("score_job", "submit", "add_company", "cleanup", "rerank", "apply_to"):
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


if __name__ == "__main__":
    unittest.main()
