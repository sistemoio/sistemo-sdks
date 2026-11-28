"""An id passed to the SDK must stay ONE path segment.

Before 0.2.6 ids were interpolated raw: "x?y#z" cut the path short, and an
HTTP stack that resolves ".." (Node's fetch does) would reach another route.
"""

from __future__ import annotations

import pathlib
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from sistemo import Client, Sandbox
from sistemo._client import _seg
from sistemo.errors import InvalidArgumentError, SistemoError


class SegTest(unittest.TestCase):
    def test_keeps_reserved_characters_inside_one_segment(self) -> None:
        self.assertEqual(_seg("../machines/x"), "..%2Fmachines%2Fx")
        self.assertEqual(_seg("x?y=1#z"), "x%3Fy%3D1%23z")

    def test_refuses_dot_segments_and_empty(self) -> None:
        for bad in ("", ".", ".."):
            with self.assertRaises(InvalidArgumentError):
                _seg(bad)


class WireTest(unittest.TestCase):
    def test_hostile_id_reaches_the_server_as_one_segment(self) -> None:
        seen: list[str] = []

        class H(BaseHTTPRequestHandler):
            def _r(self) -> None:
                seen.append(f"{self.command} {self.path}")
                body = b'{"code":"not_found","detail":"no such thing"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_DELETE = do_POST = _r

            def log_message(self, *a: object) -> None:
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = Client(api_key="sk_live_test", base_url=f"http://127.0.0.1:{srv.server_port}", max_retries=0)
            with self.assertRaises(SistemoError):
                c.delete_volume("../machines/victim")
            with self.assertRaises(SistemoError):
                Sandbox.connect("x?y=1#z", client=c)
        finally:
            srv.shutdown()
        self.assertEqual(
            seen, ["DELETE /v1/volumes/..%2Fmachines%2Fvictim", "GET /v1/machines/x%3Fy%3D1%23z"]
        )


class SourceTest(unittest.TestCase):
    def test_every_path_interpolation_goes_through_seg(self) -> None:
        root = pathlib.Path(__file__).resolve().parent.parent / "sistemo"
        paths = []
        for f in root.glob("*.py"):
            paths += re.findall(r'f"(/v1/[^"]*\{[^"]*)"', f.read_text())
        self.assertGreaterEqual(len(paths), 20, "a scan of nothing proves nothing")
        # `query` is the "?a=b" suffix built by urlencode, not an id.
        raw = [p for p in paths for e in re.findall(r"\{([^{}]+)\}", p) if not e.startswith("_seg(") and e != "query"]
        self.assertEqual(raw, [])


if __name__ == "__main__":
    unittest.main()
