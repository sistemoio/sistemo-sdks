"""sb.files against a local mock of the file routes."""

from __future__ import annotations

import builtins
import hashlib
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import sistemo
from sistemo import Client, NotFoundError, Sandbox
from sistemo import files as files_mod

PAGE = 1000


class State:
    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.parts: dict[str, bytes] = {}
        self.puts: list[dict] = []
        self.deletes = 0
        self.fail: list[tuple[int, dict]] = []  # answered first, AFTER acting
        self.change_every_read = False
        self.corrupt = False
        self.headers = True
        self.version = 0
        self.gone = False


ST = State()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def out(self, status, body=b"", headers=None):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def err(self, status, code):
        self.out(status, {"code": code, "detail": code})

    def info(self, p, sha=False):
        d = ST.files[p]
        i = {"path": p, "name": p.split("/")[-1], "type": "file", "size": len(d), "mode": "0644",
             "owner": "root", "group": "root", "mtime": "2026-12-02T00:00:00Z"}
        if sha:
            i["sha256"] = hashlib.sha256(d).hexdigest()
        return i

    def handle_any(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        route = u.path.split("/files", 1)[-1]
        if u.path == "/v1/machines/m1":
            return self.out(200, {"id": "m1", "state": "running"})
        if ST.gone:
            return self.err(404, "not_found")
        p = q.get("path", "")
        if self.command == "PUT":
            ST.puts.append({**q, "n": len(body), "type": self.headers["Content-Type"]})
            off = int(q["offset"])
            data = ST.parts.get(q["upload_id"], b"")[:off] + body
            ST.parts[q["upload_id"]] = data
            if q.get("if_absent") and p in ST.files and not ST.fail:
                return self.err(412, "precondition_failed")
            if q.get("final"):
                ST.files[p] = b"corrupt" if ST.corrupt else data
            if ST.fail:
                s, b = ST.fail.pop(0)
                return self.out(s, b)
            return self.out(200, {"upload_id": q["upload_id"], "next_offset": len(data),
                                  "file": self.info(p, True) if q.get("final") else None})
        if self.command == "DELETE":
            ST.deletes += 1
            if ST.fail:
                s, b = ST.fail.pop(0)
                return self.out(s, b)
            ST.files.pop(p, None)
            return self.out(204)
        if self.command == "POST":
            return self.err(409, "file_exists")
        if route == "":
            names = sorted(ST.files)
            start = int(q.get("cursor") or 0)
            nxt = start + 2
            return self.out(200, {"entries": [self.info(x) for x in names[start:nxt]],
                                  "next_cursor": str(nxt) if nxt < len(names) else None})
        if p not in ST.files:
            return self.err(404, "file_not_found")
        if route == "/stat":
            return self.out(200, self.info(p))
        if ST.change_every_read:
            ST.version += 1
        off = int(q.get("offset", 0))
        chunk = ST.files[p][off : off + PAGE]
        h = {}
        if ST.headers:
            h = {"X-File-Truncated": "true" if off + PAGE < len(ST.files[p]) else "false",
                 "X-File-Version": f"v{ST.version}",
                 "X-Chunk-SHA256": "0" * 64 if ST.corrupt else hashlib.sha256(chunk).hexdigest()}
        self.out(200, chunk, h)

    do_GET = do_PUT = do_POST = do_DELETE = handle_any


class FilesTest(unittest.TestCase):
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
        self.c = Client(api_key="k", base_url=f"http://127.0.0.1:{self.srv.server_port}",
                        retry_backoff=0.001, timeout=10)
        self.addCleanup(self.c.close)
        self.sb = Sandbox.connect("m1", client=self.c)
        self.f = self.sb.files

    def test_round_trip_is_byte_exact(self):
        for n in (0, 1, PAGE, PAGE + 1, 5 * PAGE):
            data = (bytes(range(256)) * (n // 256 + 1))[:n]
            info = self.f.write_bytes("/w/a b&c=é%", data)
            self.assertEqual(info.size, n)
            self.assertEqual(self.f.read_bytes("/w/a b&c=é%"), data)
        self.assertEqual(ST.puts[0]["type"], "application/octet-stream")
        self.f.write_text("/t", "héé")
        self.assertEqual(self.f.read("/t"), "héé")
        self.assertEqual(self.f.read("/t", format="bytes"), "héé".encode())

    def test_a_large_write_is_split_and_only_the_last_part_is_final(self):
        old, files_mod._WRITE_PART = files_mod._WRITE_PART, 100
        self.addCleanup(setattr, files_mod, "_WRITE_PART", old)
        self.f.write_bytes("/big", b"x" * 250)
        self.assertEqual([(p["offset"], p["n"], p.get("final")) for p in ST.puts],
                         [("0", 100, None), ("100", 100, None), ("200", 50, "true")])
        self.assertEqual(len({p["upload_id"] for p in ST.puts}), 1)

    def test_a_lost_answer_to_a_write_is_repeated_with_the_same_upload_id(self):
        ST.fail = [(503, {"code": "unavailable", "detail": "x"})]
        self.f.write_bytes("/a", b"abc")
        self.assertEqual(len(ST.puts), 2)
        self.assertEqual(ST.puts[0], ST.puts[1])

    def test_remove_is_never_retried(self):
        ST.files["/a"] = b""
        ST.fail = [(503, {"code": "unavailable", "detail": "x"})]
        with self.assertRaises(sistemo.APIError):
            self.f.remove("/a")
        self.assertEqual(ST.deletes, 1)
        self.f.remove("/a")  # a 204 with no body

    def test_corruption_is_an_error_both_ways(self):
        ST.files["/a"] = b"abc"
        ST.corrupt = True
        with self.assertRaises(sistemo.FileIntegrityError):
            self.f.read_bytes("/a")
        with self.assertRaises(sistemo.FileIntegrityError):
            self.f.write_bytes("/b", b"abc")
        ST.corrupt = False
        with self.assertRaises(sistemo.FileIntegrityError):
            self.f.read_bytes("/a", expected_sha256="0" * 64)
        self.assertEqual(self.f.read_bytes("/a", expected_sha256=hashlib.sha256(b"abc").hexdigest().upper()), b"abc")

    def test_a_changing_file_is_never_returned_mixed(self):
        ST.files["/a"] = b"x" * (2 * PAGE)
        ST.change_every_read = True
        with self.assertRaises(sistemo.FileChangedError):
            self.f.read_bytes("/a")

    def test_missing_headers_are_not_the_end_of_the_file(self):
        ST.files["/a"] = b"abc"
        ST.headers = False
        with self.assertRaises(sistemo.SistemoError):
            self.f.read_bytes("/a")

    def test_errors_are_pythons_own_too(self):
        with self.assertRaises(builtins.FileNotFoundError) as cm:
            self.f.read_bytes("/nope")
        self.assertIsInstance(cm.exception, NotFoundError)
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "file_not_found"))
        self.assertIn("[404]", str(cm.exception))
        with self.assertRaises(builtins.FileExistsError):
            self.f.mkdir("/d")
        ST.files["/a"] = b""
        with self.assertRaises(sistemo.PreconditionFailedError):
            self.f.write_bytes("/a", b"x", if_absent=True)
        self.assertNotIn("FileNotFoundError", sistemo.__all__)
        self.assertIs(sistemo.errors.api_error(409, "x", "machine_disk_full").__class__, sistemo.NotEnoughSpaceError)

    def test_exists(self):
        ST.files["/a"] = b""
        self.assertTrue(self.f.exists("/a"))
        self.assertFalse(self.f.exists("/b"))
        ST.gone = True  # the machine, not the file
        with self.assertRaises(NotFoundError):
            self.f.exists("/a")

    def test_list_pages(self):
        for n in range(5):
            ST.files[f"/{n}"] = b""
        page = self.f.list("/")
        self.assertEqual((len(page), page.next_cursor), (2, "2"))
        self.assertEqual([e.path for e in self.f.iter("/")], [f"/{n}" for n in range(5)])

    def test_bad_arguments_send_nothing(self):
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.write_bytes("/a", "text")
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.write_bytes("/a", b"x", if_sha256="")
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.write_bytes("/\udcff", b"x")
        self.assertEqual(ST.puts, [])


if __name__ == "__main__":
    unittest.main()
