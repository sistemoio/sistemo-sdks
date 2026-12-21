"""run(on_stdout=…), Sandbox(volumes=…) and the machine list's filters, on a local mock."""

from __future__ import annotations

import base64
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from sistemo import Client, InvalidArgumentError, Sandbox


class St:
    calls: list = []
    #: per stream, what each request answers: bytes, b"" for "nothing new yet"; then eof
    pages: dict = {}
    gone_after: int | None = None  # output requests answered before the machine is gone
    outputs = 0
    cancelled = False


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def out(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def answer(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        u = urlparse(self.path)
        St.calls.append((self.command, self.path, body))
        job = {"exec_id": "e1", "machine_id": "m1", "state": "running"}
        if u.path == "/v1/machines":
            return self.out(200, {"machines": [{"id": "m1"}], "next_cursor": None} if self.command == "GET" else {"id": "m1", "state": "running"})
        if u.path.endswith("/output"):
            St.outputs += 1
            if St.gone_after is not None and St.outputs > St.gone_after:
                return self.out(409, {"code": "machine_not_running", "detail": "stopped"})
            q = parse_qs(u.query)
            name, at = q["stream"][0], int(q["offset"][0])
            left = St.pages.get(name, [])
            data = left.pop(0) if left else None
            return self.out(200, {"data": base64.b64encode(data or b"").decode(), "next_offset": at + len(data or b""), "eof": data is None})
        if self.command == "DELETE":
            St.cancelled = True
            return self.out(200, dict(job, state="cancelled"))
        if self.command == "GET" and "/execs/" in u.path:
            return self.out(200, dict(job, state="succeeded", exit_code=0))
        return self.out(202, job)

    do_GET = do_POST = do_DELETE = answer


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.client = Client(api_key="k", base_url=f"http://127.0.0.1:{cls.srv.server_port}", max_retries=0)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        St.calls, St.pages, St.gone_after, St.outputs, St.cancelled = [], {}, None, 0, False


class LiveOutput(Base):
    def test_pieces_arrive_in_order_and_the_result_has_everything(self):
        euro = "€".encode()
        St.pages = {"stdout": [b"a" + euro[:1], b"", euro[1:] + b"b\n"], "stderr": [b"", b"warn"]}
        got = []
        r = Sandbox(client=self.client).run(
            "x", on_stdout=lambda t: got.append(("out", t)), on_stderr=lambda t: got.append(("err", t)))
        # A character cut in half by a page waits for its other half, and stderr is
        # heard while stdout has nothing to say.
        self.assertEqual(got, [("out", "a"), ("err", "warn"), ("out", "€b\n")])
        self.assertEqual((r.stdout, r.stderr, r.exit_code, r.ok), ("a€b\n", "warn", 0, True))

    def test_one_callback_and_the_other_stream_is_still_in_the_result(self):
        St.pages = {"stdout": [b"out"], "stderr": [b"err"]}
        got = []
        r = Sandbox(client=self.client).run("x", on_stdout=got.append)
        self.assertEqual((got, r.stdout, r.stderr), (["out"], "out", "err"))

    def test_a_cut_last_character_is_shown_not_dropped(self):
        St.pages = {"stdout": [b"a\xe2"]}
        got = []
        r = Sandbox(client=self.client).run("x", on_stdout=got.append)
        self.assertEqual(("".join(got), r.stdout), ("a\ufffd", "a\ufffd"))

    def test_a_callback_that_raises_cancels_the_command(self):
        St.pages = {"stdout": [b"one", b"two"]}

        def boom(_t):
            raise KeyError("mine")

        with self.assertRaisesRegex(KeyError, "mine"):
            Sandbox(client=self.client).run("x", on_stdout=boom)
        self.assertTrue(St.cancelled)

    def test_a_machine_that_goes_away_is_lost_with_what_was_heard(self):
        St.pages, St.gone_after = {"stdout": [b"one", b"", b"two"]}, 2
        got = []
        r = Sandbox(client=self.client).run("x", on_stdout=got.append)
        self.assertEqual((got, r.stdout, r.lost, r.ok), (["one"], "one", True, False))

    def test_without_callbacks_nothing_changes(self):
        St.pages = {"stdout": [b"out"]}
        sb = Sandbox(client=self.client)
        St.calls = []
        sb.run("x")
        kinds = [m + " " + ("output" if "/output" in p else "exec") for m, p, _ in St.calls]
        self.assertEqual(kinds, ["POST exec", "GET exec", "GET output", "GET output", "GET output"])


class VolumesAndFilters(Base):
    def test_volumes_are_sent_in_order_and_only_when_given(self):
        Sandbox(client=self.client, volumes=["v1", "v2"])
        Sandbox(client=self.client)
        Sandbox(client=self.client, volumes=[])
        bodies = [b for _, _, b in St.calls]
        self.assertEqual(bodies[0]["volumes"], ["v1", "v2"])
        self.assertTrue(all("volumes" not in b for b in bodies[1:]))
        with self.assertRaises(InvalidArgumentError):
            Sandbox(client=self.client, volumes="v1")
        self.assertEqual(len(St.calls), 3)

    def test_filters_reach_the_api_also_while_iterating(self):
        want = {"state": ["running"], "metadata[job]": ["a&b=1"], "metadata[empty]": [""], "limit": ["5"]}
        f = {"state": "running", "metadata": {"job": "a&b=1", "empty": ""}, "limit": 5}
        self.client.list_machines(**f)
        list(self.client.iter_machines(**f))
        self.client.list_machines(metadata={"job": "1"})
        self.client.list_machines()
        q = [parse_qs(urlparse(p).query, keep_blank_values=True) for _, p, _ in St.calls]
        self.assertEqual(q, [want, want, {"metadata[job]": ["1"]}, {}])

    def test_a_filter_that_could_never_match_is_refused(self):
        with self.assertRaisesRegex(InvalidArgumentError, "'job' as a string"):
            self.client.list_machines(metadata={"job": 42})
        self.assertEqual(St.calls, [])


if __name__ == "__main__":
    unittest.main()
