"""Kept-alive connections (0.3.0).

Before 0.3.0 every request opened a new connection: ~0.2 s of DNS + TCP + TLS
each time through the edge, and sb.run() makes three or more requests. These
tests run a real HTTP/1.1 server and count what actually reaches it.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from sistemo import Client, SistemoError


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.connections = 0
        self.requests: list[tuple[str, str]] = []
        # Close the connection after a response WITHOUT saying so, the way an
        # edge drops an idle keep-alive connection.
        self.drop_after_response = False
        # Receive a POST, then drop the connection without answering: the
        # case where a replay would run the command a second time.
        self.post_vanishes = False
        # The same for a DELETE: it was done, and the answer was lost.
        self.delete_vanishes = False
        # Hold the next answer this long, as a dead connection does.
        self.silent_once = 0.0


def _server(state: _State) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a):
            return

        def setup(self):
            super().setup()
            with state.lock:
                state.connections += 1

        def _answer(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            with state.lock:
                state.requests.append((self.command, self.path))
            if (self.command == "POST" and state.post_vanishes) or (
                self.command == "DELETE" and state.delete_vanishes
            ):
                self.close_connection = True
                return
            with state.lock:
                silent, state.silent_once = state.silent_once, 0.0
            if silent:
                time.sleep(silent)
            body = json.dumps({"ok": True, "path": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            if state.drop_after_response:
                self.close_connection = True

        do_GET = _answer
        do_POST = _answer
        do_DELETE = _answer

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class KeepAliveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _State()
        self.srv = _server(self.state)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.client = Client(api_key="k", base_url=f"http://127.0.0.1:{self.srv.server_port}", max_retries=2)
        self.addCleanup(self.client.close)

    def test_requests_share_one_connection(self) -> None:
        for _ in range(5):
            self.assertTrue(self.client.request("GET", "/v1/x")["ok"])
        self.assertEqual(len(self.state.requests), 5)
        self.assertEqual(self.state.connections, 1, "each request opened its own connection")

    def test_an_unsafe_post_works_on_a_kept_connection(self) -> None:
        """⚠ On Python 3.9 and 3.10 the second request on a connection reached
        the server and then raised, so a command start ran AND failed."""
        self.client.request("GET", "/v1/a")
        for _ in range(2):
            self.assertTrue(self.client.request("POST", "/v1/machines/m/execs", {"script": "x"})["ok"])
        self.assertEqual(len([r for r in self.state.requests if r[0] == "POST"]), 2)
        self.assertEqual(self.state.connections, 1)

    def test_a_dropped_connection_is_replaced_for_a_safe_call(self) -> None:
        self.state.drop_after_response = True
        self.client.request("GET", "/v1/a")
        self.assertTrue(self.client.request("GET", "/v1/b")["ok"])
        self.assertEqual([p for _, p in self.state.requests], ["/v1/a", "/v1/b"])

    def test_a_read_on_a_dead_connection_moves_to_a_new_one(self) -> None:
        """A status poll on a connection whose packets no longer arrive hung for
        the whole timeout (120 s) before it was sent again."""
        self.client.request("GET", "/v1/a")
        self.state.silent_once = 4.0
        started = time.monotonic()
        with mock.patch("sistemo._client._ANSWER_STARTS_WITHIN", 0.3):
            self.assertTrue(self.client.request("GET", "/v1/b")["ok"])
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.state.connections, 2)

    def test_a_write_still_waits_the_whole_timeout(self) -> None:
        self.state.silent_once = 1.0
        with mock.patch("sistemo._client._ANSWER_STARTS_WITHIN", 0.2):
            self.assertTrue(self.client.request("POST", "/v1/x", {"a": 1}, idempotency_key="k")["ok"])
        self.assertEqual(len(self.state.requests), 1)

    def test_max_retries_0_is_never_sent_twice_on_a_kept_connection(self) -> None:
        """⚠ 0.3.0 resent a DELETE after a dropped connection even with
        max_retries=0. files.remove uses it because a second delete could remove
        a file created at that path since."""
        self.client.request("GET", "/v1/a")
        self.state.delete_vanishes = True
        with self.assertRaises(SistemoError):
            self.client.request("DELETE", "/v1/f", max_retries=0)
        self.assertEqual(len([r for r in self.state.requests if r[0] == "DELETE"]), 1)

    def test_an_unsafe_post_is_never_sent_twice_on_a_kept_connection(self) -> None:
        """⚠ A POST without an Idempotency-Key (a command start) is never
        replayed after the connection drops: the server may have received it
        and started the command. The caller gets a connection error instead."""
        self.client.request("GET", "/v1/a")  # the POST below goes on a kept connection
        self.state.post_vanishes = True
        with self.assertRaises(SistemoError) as cm:
            self.client.request("POST", "/v1/machines/m/execs", {"script": "x"})
        self.assertIn("connection error", str(cm.exception))
        posts = [r for r in self.state.requests if r[0] == "POST"]
        self.assertEqual(len(posts), 1, "an unsafe POST reached the server twice")

    def test_a_dropped_connection_replays_a_post_with_an_idempotency_key(self) -> None:
        self.state.drop_after_response = True
        self.client.request("GET", "/v1/a")
        out = self.client.request("POST", "/v1/machines", {"name": "x"}, idempotency_key="k-1")
        self.assertTrue(out["ok"])
        self.assertEqual([r for r in self.state.requests if r[0] == "POST"], [("POST", "/v1/machines")])

    def test_threads_do_not_share_a_connection(self) -> None:
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                for _ in range(10):
                    self.client.request("GET", "/v1/x")
            except BaseException as e:  # noqa: BLE001 — collected and asserted below
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.state.requests), 80)
        self.assertLessEqual(self.state.connections, 8)

    def test_a_configured_proxy_is_still_used(self) -> None:
        """urllib honours HTTP(S)_PROXY; a raw connection would silently skip a
        corporate proxy. With one configured, requests go through it (here the
        test server plays the proxy and receives the absolute URL)."""
        port = self.srv.server_port
        env = {"http_proxy": f"http://127.0.0.1:{port}", "HTTP_PROXY": f"http://127.0.0.1:{port}", "no_proxy": "", "NO_PROXY": ""}
        with mock.patch.dict(os.environ, env):
            c = Client(api_key="k", base_url="http://api.example.invalid", max_retries=0)
            out = c.request("GET", "/v1/x")
        self.assertEqual(out["path"], "http://api.example.invalid/v1/x")

    def _tunnel(self, proxy_auth: str = "") -> tuple[Client, list[bytes]]:
        """A Client for an https API behind a CONNECT proxy that leads to the
        test server. TLS itself is left out: the fake context passes the socket
        through, so what is tested is the tunnel and its reuse."""
        connects: list[bytes] = []
        upstream = self.srv.server_port
        lsock = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(lsock.close)

        def pump(a: socket.socket, b: socket.socket) -> None:
            try:
                while True:
                    d = a.recv(65536)
                    if not d:
                        break
                    b.sendall(d)
            except OSError:
                pass
            finally:
                for s in (a, b):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        def accept() -> None:
            while True:
                try:
                    c, _ = lsock.accept()
                except OSError:
                    return
                head = b""
                while b"\r\n\r\n" not in head:
                    head += c.recv(4096)
                connects.append(head)
                u = socket.create_connection(("127.0.0.1", upstream))
                c.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                threading.Thread(target=pump, args=(c, u), daemon=True).start()
                threading.Thread(target=pump, args=(u, c), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        url = f"http://{proxy_auth}127.0.0.1:{lsock.getsockname()[1]}"
        p = mock.patch.dict(os.environ, {"https_proxy": url, "HTTPS_PROXY": url, "no_proxy": "", "NO_PROXY": ""})
        p.start()
        self.addCleanup(p.stop)
        c = Client(api_key="k", base_url="https://api.example.invalid", max_retries=0)
        c._ssl_context = _NoTLS()
        self.addCleanup(c.close)
        return c, connects

    def test_requests_share_one_tunnel_through_a_proxy(self) -> None:
        """0.3.0 opened a CONNECT tunnel and a TLS session for every request."""
        c, connects = self._tunnel()
        for _ in range(5):
            self.assertEqual(c.request("GET", "/v1/x")["path"], "/v1/x")
        self.assertEqual(len(connects), 1)
        self.assertTrue(connects[0].startswith(b"CONNECT api.example.invalid:443 "), connects[0])
        self.assertNotIn(b"Bearer", connects[0], "the API key must not reach the proxy")
        self.assertNotIn(b"Proxy-Authorization", connects[0])

    def test_proxy_credentials_go_to_the_proxy_only(self) -> None:
        c, connects = self._tunnel("us%40er:p%3Aw@")
        c.request("GET", "/v1/x")
        want = base64.b64encode(b"us@er:p:w")
        self.assertIn(b"Proxy-Authorization: Basic " + want, connects[0])

    def test_a_changed_proxy_setting_is_followed(self) -> None:
        c, connects = self._tunnel()
        c.request("GET", "/v1/x")
        with mock.patch.dict(os.environ, {"no_proxy": "*", "NO_PROXY": "*"}):
            with self.assertRaises(SistemoError):  # the name does not resolve without the proxy
                c.request("GET", "/v1/x")
        self.assertEqual(len(connects), 1)


class _NoTLS:
    """Stands in for an SSLContext and leaves the socket as it is."""

    verify_mode = ssl.CERT_REQUIRED
    check_hostname = True
    post_handshake_auth = None

    def wrap_socket(self, sock, server_hostname=None):
        assert server_hostname == "api.example.invalid", "TLS must name the API, not the proxy"
        return sock



class TestRedirects(unittest.TestCase):
    """The API key is sent to the API's own origin only."""

    def _serve(self, location=None):
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                return

            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                if location and self.path == "/v1/start":
                    self.send_response(302)
                    self.send_header("Location", location(self.server.server_port))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_port, seen

    def _get(self, port):
        with mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}):
            Client(api_key="sk_test_x", base_url=f"http://127.0.0.1:{port}").request("GET", "/v1/start")

    def test_another_origin_never_gets_the_key(self):
        other, got = self._serve()
        for host in ("127.0.0.1", "localhost"):
            port, _ = self._serve(lambda _p, host=host: f"http://{host}:{other}/v1/end")
            self._get(port)
        self.assertEqual(got, [("/v1/end", None)] * 2)

    def test_the_same_origin_still_does(self):
        port, seen = self._serve(lambda p: f"http://127.0.0.1:{p}/v1/end")
        self._get(port)
        self.assertEqual(seen[-1], ("/v1/end", "Bearer sk_test_x"))

    def test_a_change_of_scheme_is_another_origin(self):
        from sistemo._client import _origin

        self.assertNotEqual(_origin("https://api.test/a"), _origin("http://api.test/a"))
        self.assertEqual(_origin("https://api.test/a"), _origin("https://API.test:443/b"))


if __name__ == "__main__":
    unittest.main()
