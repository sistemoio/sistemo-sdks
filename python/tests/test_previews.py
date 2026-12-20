"""sb.preview() and sb.previews against a local mock of the preview routes."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sistemo import (
    APIError,
    AuthError,
    Client,
    InvalidArgumentError,
    PreviewLimitError,
    PublicPreviewRequiresPaymentError,
    PublicPreviewUnavailableError,
    Sandbox,
)

TOKEN = "tok_" + "x" * 40


class State:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.answer: tuple[int, dict] | None = None  # the next create's refusal
        self.creates = 0


ST = State()


def link(pid="abcdefghijklmnop", token=True):
    d = {
        "id": pid, "machine_id": "m1", "port": 3000, "public": False,
        "host": f"3000-{pid}.sistemo.run", "state": "active",
        "expires_at": "2026-12-14T10:00:00Z", "created_at": "2026-12-14T09:00:00Z",
        "revoked_at": None, "revoked_reason": None, "requests": 3, "bytes": 1200,
    }
    if token:
        d.update(url=f"https://3000-{pid}.sistemo.run/#sp={TOKEN}", token=TOKEN)
    return d


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def out(self, status, body=None):
        raw = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_any(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        ST.calls.append((self.command, self.path, body))
        if self.path == "/v1/machines/m1" and self.command == "GET":
            return self.out(200, {"id": "m1", "state": "running"})
        if self.path.startswith("/v1/machines/m1/previews") and self.command == "POST":
            ST.creates += 1
            if ST.answer:
                status, err = ST.answer
                return self.out(status, err)
            d = link()
            if "allow_cidrs" in body:
                d["allow_cidrs"] = body["allow_cidrs"]
            return self.out(201, d)
        if self.path.startswith("/v1/machines/m1/previews") and self.command == "GET":
            return self.out(200, {"previews": [link(token=False)], "next_cursor": "c2"})
        if self.path.startswith("/v1/machines/m1/previews") and self.command == "DELETE":
            return self.out(204)
        return self.out(404, {"code": "not_found", "detail": "no route"})

    do_GET = do_POST = do_DELETE = handle_any


class PreviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        ST.__init__()
        self.c = Client(api_key="k", base_url=f"http://127.0.0.1:{self.srv.server_port}", retry_backoff=0.001, timeout=10)
        self.addCleanup(self.c.close)
        self.sb = Sandbox.connect("m1", client=self.c)

    def test_create_sends_port_lifetime_and_public(self):
        p = self.sb.preview(3000, expires_in=600)
        self.assertIsNone(p.purpose)  # only a desktop link has one
        method, path, body = ST.calls[-1]
        self.assertEqual((method, path), ("POST", "/v1/machines/m1/previews"))
        self.assertEqual(body, {"port": 3000, "expires_in": 600, "public": False})
        self.assertEqual(p.token, TOKEN)
        self.assertTrue(p.url.endswith("#sp=" + TOKEN))
        self.assertEqual(p.host, "3000-abcdefghijklmnop.sistemo.run")
        self.assertEqual(p.expires_at.year, 2026)

    def test_repr_never_shows_the_token(self):
        p = self.sb.preview(3000)
        self.assertNotIn(TOKEN, repr(p))
        self.assertNotIn("#sp=", repr(p))

    def test_list_has_no_tokens_and_pages(self):
        page = self.sb.previews.list(limit=10)
        self.assertEqual(len(page), 1)
        self.assertIsNone(page[0].token)
        self.assertIsNone(page[0].url)
        self.assertEqual(page.next_cursor, "c2")
        self.assertEqual((page[0].requests, page[0].bytes), (3, 1200))
        self.assertEqual(ST.calls[-1][1], "/v1/machines/m1/previews?limit=10")

    def test_revoke_one_and_all(self):
        p = self.sb.preview(3000)
        self.sb.previews.revoke(p)
        self.assertEqual(ST.calls[-1][:2], ("DELETE", "/v1/machines/m1/previews/abcdefghijklmnop"))
        self.sb.previews.revoke("ponmlkjihgfedcba")
        self.assertEqual(ST.calls[-1][1], "/v1/machines/m1/previews/ponmlkjihgfedcba")
        self.sb.previews.revoke_all()
        self.assertEqual(ST.calls[-1][:2], ("DELETE", "/v1/machines/m1/previews"))

    def test_public_on_a_free_account_is_its_own_error_not_an_auth_error(self):
        ST.answer = (403, {"code": "public_preview_requires_payment", "detail": "pay"})
        with self.assertRaises(PublicPreviewRequiresPaymentError) as cm:
            self.sb.preview(3000, public=True)
        self.assertNotIsInstance(cm.exception, AuthError)
        self.assertIsInstance(cm.exception, APIError)
        ST.answer = (403, {"code": "public_preview_unavailable", "detail": "not yet"})
        with self.assertRaises(PublicPreviewUnavailableError) as cm:
            self.sb.preview(3000, public=True)
        self.assertNotIsInstance(cm.exception, AuthError)
        # Counter-guard: a plain 403 is still an AuthError.
        ST.answer = (403, {"code": "forbidden", "detail": "read key"})
        with self.assertRaises(AuthError):
            self.sb.preview(3000)

    def test_limit_is_its_own_error(self):
        ST.answer = (409, {"code": "preview_limit", "detail": "20"})
        with self.assertRaises(PreviewLimitError):
            self.sb.preview(3000)

    def test_a_failed_create_is_not_retried(self):
        ST.answer = (502, {"code": "internal_error", "detail": "x"})
        with self.assertRaises(APIError):
            self.sb.preview(3000)
        self.assertEqual(ST.creates, 1, "a create must not be retried: a second link nobody holds the token of")

    def test_arguments_are_checked_before_sending(self):
        for bad in (0, 65536, "3000", True, 3000.0):
            with self.assertRaises(InvalidArgumentError):
                self.sb.preview(bad)
        for bad in (59, 86401, "600"):
            with self.assertRaises(InvalidArgumentError):
                self.sb.preview(3000, expires_in=bad)
        self.assertFalse(any(c[0] == "POST" for c in ST.calls))

    def test_allow_cidrs(self):
        p = self.sb.preview(3000, allow_cidrs=["203.0.113.0/24", "2001:db8::1"])
        self.assertEqual(ST.calls[-1][2]["allow_cidrs"], ["203.0.113.0/24", "2001:db8::1"])
        self.assertEqual(p.allow_cidrs, ("203.0.113.0/24", "2001:db8::1"))
        # Absent or empty: not sent (the 0.4.0 body), and no list on the link.
        p = self.sb.preview(3000, allow_cidrs=[])
        self.assertNotIn("allow_cidrs", ST.calls[-1][2])
        self.assertEqual(p.allow_cidrs, ())
        n = len(ST.calls)
        for bad in ("203.0.113.0/24", [""], [None], ["10.0.0.0/8", 7], [f"10.0.0.{i}" for i in range(21)]):
            with self.assertRaises(InvalidArgumentError, msg=repr(bad)):
                self.sb.preview(3000, allow_cidrs=bad)
        self.assertEqual(len(ST.calls), n, "a refused list must not reach the API")
        self.sb.preview(3000, allow_cidrs=(f"10.0.0.{i}" for i in range(20)))  # any iterable of 20
        self.assertEqual(len(ST.calls[-1][2]["allow_cidrs"]), 20)

    def test_no_get_host(self):
        # Deliberately no get_host(): a bare host name opens nothing without the
        # token, and a method named like that would suggest it does.
        self.assertFalse(hasattr(self.sb, "get_host"))


if __name__ == "__main__":
    unittest.main()
