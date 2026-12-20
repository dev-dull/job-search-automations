"""The assembled app over real HTTP: bearer auth in front, then the SDK's Host
and Origin checks. Starts uvicorn on a free local port.

Needs the MCP SDK (requirements.txt); skipped when it isn't installed.
"""

import json
import os
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import mcp  # noqa: F401
    import uvicorn
except ImportError:  # pragma: no cover - depends on the environment
    mcp = None

import guard  # noqa: E402

TOKEN = "t" * 40
INIT = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "test", "version": "0"}}}).encode()


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipIf(mcp is None, "MCP SDK not installed")
class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import server
        cls.port = _free_port()
        settings = guard.Settings(token=TOKEN, job_store_url="http://127.0.0.1:9",
                                  allowed_hosts=(f"127.0.0.1:{cls.port}",),
                                  max_failed_auth=1000)
        config = uvicorn.Config(server.build_app(settings), host="127.0.0.1",
                                port=cls.port, log_level="error", access_log=False)
        cls.uv = uvicorn.Server(config)
        cls.thread = threading.Thread(target=cls.uv.run, daemon=True)
        cls.thread.start()
        deadline = time.time() + 10
        while not cls.uv.started and time.time() < deadline:
            time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.uv.should_exit = True
        cls.thread.join(5)

    def post(self, *, token=TOKEN, host=None, origin=None, path="/mcp"):
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if host:
            headers["Host"] = host
        if origin:
            headers["Origin"] = origin
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}",
                                     data=INIT, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as err:
            with err:
                return err.code

    def test_initialize_with_token(self):
        self.assertEqual(self.post(), 200)

    def test_no_token(self):
        self.assertEqual(self.post(token=None), 401)

    def test_browser_origin_is_refused_even_with_a_token(self):
        self.assertEqual(self.post(origin="https://evil.example"), 403)

    def test_unknown_host_is_refused_even_with_a_token(self):
        self.assertIn(self.post(host="evil.example"), (400, 421))

    def test_healthz_needs_no_token(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=5) as resp:
            self.assertEqual(resp.status, 200)


if __name__ == "__main__":
    unittest.main()
