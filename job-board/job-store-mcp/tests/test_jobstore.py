"""The job-store HTTP client, against a stub server. Stdlib only."""

import json
import os
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jobstore import JobStoreClient, JobStoreError  # noqa: E402


class Stub(BaseHTTPRequestHandler):
    requests = []
    old_store = False

    def log_message(self, *args):
        pass

    def _send(self, status, payload=None, headers=()):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        Stub.requests.append(("GET", self.path, dict(self.headers)))
        path = urllib.parse.urlparse(self.path).path
        if path == "/jobs":
            self._send(200, [{"id": 1}])
        elif path == "/jobs/score":
            self._send(404, {"error": "not scored"})
        elif path == "/jobs/seen":
            if Stub.old_store:
                self._send(404)  # a job-store from before the MCP API
            else:
                self._send(200, {"seen": False})
        elif path == "/":
            self._send(500, {"error": "the inbox must never be fetched"})
        elif path == "/html":
            self.send_response(200)
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"<html>")
        else:
            self._send(404, {"error": "job not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode()
        Stub.requests.append(("POST", self.path, dict(self.headers), body))
        if self.path.endswith("/dismiss"):
            self._send(200, {"id": 1, "status": "closed"})
        elif self.path.endswith("/apply"):
            self._send(302, headers=[("Location", "/")])  # an older job-store
        elif self.path.endswith("/outcome"):
            self._send(200, {"id": 1, "status": "discovered"})
        elif self.path == "/jobs/score":
            Stub.submitted = (dict(self.headers), body)
            self._send(200, {"id": 9, "status": "ranked", "fit_score": 70})
        elif self.path.endswith("/empty"):
            self._send(200)
        elif self.path.endswith("/badbytes"):
            self.send_response(200)
            self.send_header("Content-Length", "1")
            self.end_headers()
            self.wfile.write(b"\xff")
        elif self.path.endswith("/truncated"):
            self.send_response(200)
            self.send_header("Content-Length", "12")
            self.end_headers()
            self.wfile.write(b'{"id": 1}')  # 9 of the 12 bytes promised
        else:
            self._send(404, {"error": "job not found"})


class JobStoreClientTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = JobStoreClient(f"http://127.0.0.1:{cls.server.server_port}/")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        Stub.requests.clear()
        Stub.old_store = False

    def test_list_jobs_sends_filters_and_accept(self):
        self.assertEqual(self.client.list_jobs(status="open", gated=False, since="24h", limit=5),
                         [{"id": 1}])
        method, path, headers = Stub.requests[0]
        query = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
        self.assertEqual(query, {"status": ["open"], "gated": ["0"], "since": ["24h"], "limit": ["5"]})
        self.assertEqual(headers["Accept"], "application/json")

    def test_unset_filters_are_not_sent(self):
        self.client.list_jobs()
        self.assertEqual(Stub.requests[0][1], "/jobs")

    def test_writes_send_expected_url_after_checking_the_api(self):
        self.assertEqual(self.client.dismiss(1, "https://x/jobs/1")["status"], "closed")
        self.assertEqual([r[1] for r in Stub.requests],
                         ["/jobs/seen?url=https%3A%2F%2Fexample.com%2F", "/jobs/1/dismiss"])
        self.assertEqual(urllib.parse.parse_qs(Stub.requests[1][3]),
                         {"expected_url": ["https://x/jobs/1"]})
        # checked again before every write, in case the job-store was rolled back
        Stub.old_store = True
        with self.assertRaises(JobStoreError):
            self.client.dismiss(1, "https://x/jobs/1")
        self.assertEqual(sum(r[0] == "POST" for r in Stub.requests), 1)

    def test_old_job_store_gets_no_writes(self):
        Stub.old_store = True
        with self.assertRaises(JobStoreError) as ctx:
            self.client.dismiss(1, "https://x/jobs/1")
        self.assertIn("too old", str(ctx.exception))
        self.assertFalse(any(r[0] == "POST" for r in Stub.requests))

    def test_redirect_is_an_error_and_is_not_followed(self):
        with self.assertRaises(JobStoreError) as ctx:
            self.client.mark_applied(1, "https://x/jobs/1")
        self.assertEqual(ctx.exception.status, 302)
        self.assertNotIn("/", [r[1] for r in Stub.requests])

    def test_outcome_posts_form(self):
        self.client.record_outcome(1, {"callback": "1", "notes": "a b"}, "https://x/jobs/1")
        _, _, headers, body = Stub.requests[-1]
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(urllib.parse.parse_qs(body),
                         {"callback": ["1"], "notes": ["a b"], "expected_url": ["https://x/jobs/1"]})

    def test_truncated_write_answer_says_the_write_may_have_happened(self):
        with self.assertRaises(JobStoreError) as ctx:
            self.client._request("POST", "/jobs/1/truncated", form={})
        self.assertIn("may or may not have happened", str(ctx.exception))

    def test_unusable_write_answers_say_the_write_may_have_happened(self):
        for path in ("/jobs/1/empty", "/jobs/1/badbytes"):
            with self.assertRaises(JobStoreError, msg=path) as ctx:
                self.client._request("POST", path, form={})
            self.assertIn("may or may not have happened", str(ctx.exception))

    def test_submit_posts_json_to_score(self):
        out = self.client.submit(url="https://x/jobs/1", title="T", description="d" * 120,
                                 company=None, discovered_by="mcp:test")
        self.assertEqual(out["id"], 9)
        headers, body = Stub.submitted
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(json.loads(body), {"url": "https://x/jobs/1", "title": "T",
                                            "description": "d" * 120,
                                            "discovered_by": "mcp:test", "strict": True})

    def test_unscored_url_is_none_not_an_error(self):
        self.assertIsNone(self.client.get_score("https://example.com/x"))

    def test_errors_carry_status_and_message(self):
        with self.assertRaises(JobStoreError) as ctx:
            self.client.get_job(99)
        self.assertEqual(ctx.exception.status, 404)
        self.assertIn("job not found", str(ctx.exception))

    def test_non_json_is_an_error(self):
        with self.assertRaises(JobStoreError):
            self.client._request("GET", "/html")

    def test_unreachable(self):
        client = JobStoreClient("http://127.0.0.1:9", timeout=2)
        with self.assertRaises(JobStoreError) as ctx:
            client.list_jobs()
        self.assertIsNone(ctx.exception.status)

    def test_rejects_non_http_url(self):
        with self.assertRaises(ValueError):
            JobStoreClient("file:///etc/passwd")


if __name__ == "__main__":
    unittest.main()
