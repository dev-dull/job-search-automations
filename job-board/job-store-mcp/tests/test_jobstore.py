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
            self._send(302, headers=[("Location", "/")])  # an older job-store
        elif self.path.endswith("/outcome"):
            self._send(200, {"id": 1, "status": "discovered"})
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

    def test_redirect_from_a_write_is_success_and_not_followed(self):
        self.assertTrue(self.client.dismiss(1)["ok"])
        self.assertEqual([r[1] for r in Stub.requests], ["/jobs/1/dismiss"])

    def test_outcome_posts_form(self):
        self.client.record_outcome(1, {"callback": "1", "notes": "a b"})
        _, _, headers, body = Stub.requests[0]
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(urllib.parse.parse_qs(body), {"callback": ["1"], "notes": ["a b"]})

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
