"""The free plan's daily time: ephemeral machines, keep(), and the daily limit."""

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from sistemo import Client, DailyLimitError, InvalidArgumentError, QuotaExceededError, RateLimitError, Sandbox


class _API(BaseHTTPRequestHandler):
    calls: list = []
    answers: list = []  # (status, body, headers), used before the default answer

    def _serve(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        _API.calls.append((self.command, self.path, body))
        if _API.answers:
            status, out, headers = _API.answers.pop(0)
        else:
            asked = (body or {}).get("ephemeral", True)
            status, out, headers = (201 if self.command == "POST" else 200), {"id": "m1", "state": "running", "ephemeral": asked}, {}
        data = json.dumps(out).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = do_DELETE = _serve

    def log_message(self, *_):
        pass


class TestEphemeral(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _API)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _API.calls, _API.answers = [], []
        self.client = Client(api_key="sk_test", base_url=f"http://127.0.0.1:{self.server.server_port}")

    def test_omitted_is_not_sent(self):
        """An API from before the daily limit refuses a field it does not know."""
        sb = Sandbox(client=self.client)
        self.assertNotIn("ephemeral", _API.calls[0][2])
        self.assertTrue(sb.ephemeral)  # what the API answered

    def test_both_values_are_sent(self):
        for value in (True, False):
            _API.calls = []
            self.assertIs(Sandbox(client=self.client, ephemeral=value).ephemeral, value)
            self.assertIs(_API.calls[0][2]["ephemeral"], value)

    def test_only_a_bool(self):
        """"false" is truthy: it would ask for the opposite."""
        for bad in ("false", 0, 1):
            with self.assertRaises(InvalidArgumentError):
                Sandbox(client=self.client, ephemeral=bad)
        self.assertEqual(_API.calls, [])

    def test_keep(self):
        sb = Sandbox(client=self.client)
        self.assertIs(sb.keep(), sb)
        self.assertEqual(_API.calls[-1], ("PATCH", "/v1/machines/m1", {"ephemeral": False}))
        self.assertFalse(sb.ephemeral)

    def test_keep_is_retried(self):
        """Lost once, a machine the user asked to keep would be deleted."""
        sb = Sandbox(client=self.client)
        _API.answers = [(503, {"code": "unavailable", "detail": "busy"}, {"Retry-After": "0"})]
        self.assertFalse(sb.keep().ephemeral)
        self.assertEqual(len([c for c in _API.calls if c[0] == "PATCH"]), 2)

    def test_a_second_kept_machine(self):
        sb = Sandbox(client=self.client)
        _API.answers = [(403, {"code": "quota_exceeded", "detail": "the free plan keeps 1"}, {})]
        with self.assertRaises(QuotaExceededError):
            sb.keep()
        self.assertTrue(sb.ephemeral)

    def test_an_older_api(self):
        _API.answers = [(201, {"id": "m1", "state": "running"}, {})]
        self.assertIs(Sandbox(client=self.client).ephemeral, False)

    def test_connect_reads_it(self):
        self.assertTrue(Sandbox.connect("m1", client=self.client).ephemeral)

    def test_daily_limit_is_raised_at_once(self):
        used = (429, {"code": "daily_limit", "detail": "again at 2026-12-31 00:00 UTC", "retryable": True}, {"Retry-After": "28800"})
        sb = Sandbox(client=self.client)
        for call in (lambda: Sandbox(client=self.client), sb.boot):
            _API.answers = [used]
            began = time.monotonic()
            with self.assertRaises(DailyLimitError) as cm:
                call()
            self.assertLess(time.monotonic() - began, 2)
            self.assertIsInstance(cm.exception, RateLimitError)
            self.assertEqual(cm.exception.retry_after, 28800)
            self.assertIn("00:00 UTC", cm.exception.detail)
            self.assertEqual(_API.answers, [])


if __name__ == "__main__":
    unittest.main()
