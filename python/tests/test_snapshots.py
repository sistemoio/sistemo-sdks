"""create_snapshot(wait=True), get_machine and get_snapshot against a local mock."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sistemo import Client, NotFoundError, Sandbox, SistemoError


class H(BaseHTTPRequestHandler):
    calls: list = []
    states: list = []  # the snapshot's state in each answer; the last one stays

    def log_message(self, *a):
        pass

    def out(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        H.calls.append(f"{self.command} {self.path}")
        if self.path == "/v1/machines/m1":
            return self.out(200, {"id": "m1", "name": "box", "state": "running"})
        if self.path in ("/v1/machines/m1/snapshots", "/v1/snapshots/s1"):
            state = H.states.pop(0) if len(H.states) > 1 else H.states[0]
            return self.out(200, {"id": "s1", "state": state})
        self.out(404, {"code": "not_found", "detail": "no"})

    do_GET = do_POST = answer


class Snapshots(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.client = Client(api_key="k", base_url=f"http://127.0.0.1:{cls.srv.server_port}")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def box(self, *states):
        sb = Sandbox.connect("m1", client=self.client)
        H.calls, H.states = [], list(states)
        return sb

    def test_without_wait_it_is_one_request(self):
        self.assertEqual(self.box("creating").create_snapshot("a")["state"], "creating")
        self.assertEqual(H.calls, ["POST /v1/machines/m1/snapshots"])

    def test_wait_polls_until_ready(self):
        self.assertEqual(self.box("creating", "creating", "ready").create_snapshot("a", wait=True)["state"], "ready")
        self.assertEqual(H.calls, ["POST /v1/machines/m1/snapshots"] + ["GET /v1/snapshots/s1"] * 2)

    def test_wait_asks_nothing_when_already_ready(self):
        self.box("ready").create_snapshot("a", wait=True)
        self.assertEqual(len(H.calls), 1)

    def test_wait_raises_on_a_failed_snapshot_and_at_the_deadline(self):
        with self.assertRaisesRegex(SistemoError, "s1 is error"):
            self.box("creating", "error").create_snapshot("a", wait=True)
        with self.assertRaisesRegex(SistemoError, "s1 is still being created"):
            self.box("creating").create_snapshot("a", wait=True, timeout=0.3)

    def test_get_one(self):
        self.box("ready")
        self.assertEqual(self.client.get_machine("m1")["name"], "box")
        self.assertEqual(self.client.get_snapshot("s1")["id"], "s1")
        with self.assertRaises(NotFoundError):
            self.client.get_machine("other")


if __name__ == "__main__":
    unittest.main()
