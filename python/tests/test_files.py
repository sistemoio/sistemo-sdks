"""sb.files against a local mock of the file routes."""

from __future__ import annotations

import base64
import builtins
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import sistemo
from sistemo import Client, NotFoundError, Sandbox
from sistemo import _upload as upload_mod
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
        self.dirs = set()
        self.missing_dir = None
        self.batches = []
        self.batch_room = 4 << 20
        self.parallel = None  # a Parallel when the sandbox takes parts in any order


class Parallel:
    """A sandbox that takes parts in any order, as the guest agent does."""

    def __init__(self, at_once=99, delay=0.02):
        self.lock = threading.Lock()
        self.at_once, self.delay = at_once, delay
        self.running = self.most = self.limited = 0
        self.ranges: dict[int, bytes] = {}
        self.refuse: dict[int, tuple[int, str]] = {}  # offset -> answer, every time
        self.slow: dict[int, float] = {}
        self.drop: dict[int, int] = {}  # offset -> how many times its connection dies

    def put(self, h, q, body):
        off, final = int(q["offset"]), bool(q.get("final"))
        with self.lock:
            self.running += 1
            self.most = max(self.most, self.running)
            over = self.running > self.at_once
            self.limited += over
        try:
            if over:
                return h.out(429, {"code": "rate_limited", "detail": "x"}, {"Retry-After": "0"})
            time.sleep(self.slow.get(off, self.delay))
            if off in self.refuse:
                return h.err(*self.refuse[off])
            if self.drop.get(off):
                self.drop[off] -= 1
                h.close_connection = True
                return h.connection.close()
            with self.lock:
                if body:
                    self.ranges[off] = body
                data = b""
                while len(data) in self.ranges:
                    data += self.ranges[len(data)]
                if final and (len(data) != off + len(body) or sum(map(len, self.ranges.values())) != len(data)):
                    return h.err(409, "upload_conflict")
                if final:
                    ST.files[q["path"]] = data
            h.out(200, {"upload_id": q["upload_id"], "next_offset": off + len(body), "parallel": not final,
                        "file": h.info(q["path"], True) if final else None})
        finally:
            with self.lock:
                self.running -= 1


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
        if self.command == "PUT" and ST.missing_dir and p.startswith(ST.missing_dir):
            return self.err(404, "file_not_found")
        if self.command == "PUT":
            ST.puts.append({**q, "n": len(body), "type": self.headers["Content-Type"]})
            if ST.parallel:
                return ST.parallel.put(self, q, body)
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
        if route == "/batch":
            ops = json.loads(body)["ops"]
            ST.batches.append(ops)
            res, room = [], ST.batch_room
            for op in ops:
                r = {"path": op["path"], "ok": True, "attempted": True}
                if op["op"] == "write" and ST.missing_dir and op["path"].startswith(ST.missing_dir):
                    r.update(ok=False, code="file_not_found")
                elif op["op"] == "write":
                    ST.files[op["path"]] = base64.b64decode(op["data"])
                elif op["path"] not in ST.files:
                    r.update(ok=False, code="file_not_found")
                elif len(ST.files[op["path"]]) > room:
                    r.update(ok=False, code="file_too_large")
                else:
                    room -= len(ST.files[op["path"]])
                    r["data"] = base64.b64encode(ST.files[op["path"]]).decode()
                res.append(r)
            return self.out(200, {"results": res})
        if route == "/url":
            return self.out(200, {"url": "http://x/" + json.loads(body)["op"] + json.loads(body)["path"], "method": "GET"})
        if route == "/mkdir":
            p = json.loads(body)["path"]
            if p in ST.files or p == "/d":
                return self.err(409, "file_exists")
            ST.dirs.add(p)
            ST.missing_dir = None
            return self.out(200, {"path": p, "name": p, "type": "dir", "size": 0, "mode": "0755", "owner": "root", "group": "root", "mtime": "x"})
        if route == "":
            names = sorted(ST.files)
            start = int(q.get("cursor") or 0)
            nxt = start + 2
            return self.out(200, {"entries": [self.info(x) for x in names[start:nxt]],
                                  "next_cursor": str(nxt) if nxt < len(names) else None})
        if route == "/stat" and p in ST.dirs:
            return self.out(200, {"path": p, "name": p, "type": "dir", "size": 0, "mode": "0755", "owner": "root", "group": "root", "mtime": "x"})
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
                 "X-File-Size": str(len(ST.files[p])),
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
            info = self.f.write("/w/a b&c=é%", data)
            self.assertEqual(info.size, n)
            self.assertEqual(self.f.read("/w/a b&c=é%", "bytes"), data)
        self.assertEqual(ST.puts[0]["type"], "application/octet-stream")
        self.f.write("/t", "héé")
        self.assertEqual(self.f.read("/t"), "héé")
        self.assertEqual(self.f.read("/t", format="bytes"), "héé".encode())

    def test_a_large_write_is_split_and_only_the_last_part_is_final(self):
        old, files_mod._WRITE_PART = files_mod._WRITE_PART, 100
        self.addCleanup(setattr, files_mod, "_WRITE_PART", old)
        self.f.write("/big", b"x" * 250)
        self.assertEqual([(p["offset"], p["n"], p.get("final")) for p in ST.puts],
                         [("0", 100, None), ("100", 100, None), ("200", 50, "true")])
        self.assertEqual(len({p["upload_id"] for p in ST.puts}), 1)

    def test_a_lost_answer_to_a_write_is_repeated_with_the_same_upload_id(self):
        ST.fail = [(503, {"code": "unavailable", "detail": "x"})]
        self.f.write("/a", b"abc")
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
            self.f.read("/a", "bytes")
        with self.assertRaises(sistemo.FileIntegrityError):
            self.f.write("/b", b"abc")
        ST.corrupt = False
        with self.assertRaises(sistemo.FileIntegrityError):
            self.f.read("/a", "bytes", expected_sha256="0" * 64)
        self.assertEqual(self.f.read("/a", "bytes", expected_sha256=hashlib.sha256(b"abc").hexdigest().upper()), b"abc")

    def test_a_changing_file_is_never_returned_mixed(self):
        ST.files["/a"] = b"x" * (2 * PAGE)
        ST.change_every_read = True
        with self.assertRaises(sistemo.FileChangedError):
            self.f.read("/a", "bytes")

    def test_missing_headers_are_not_the_end_of_the_file(self):
        ST.files["/a"] = b"abc"
        ST.headers = False
        with self.assertRaises(sistemo.SistemoError):
            self.f.read("/a", "bytes")

    def test_errors_are_pythons_own_too(self):
        with self.assertRaises(builtins.FileNotFoundError) as cm:
            self.f.read("/nope", "bytes")
        self.assertIsInstance(cm.exception, NotFoundError)
        self.assertEqual((cm.exception.status, cm.exception.code), (404, "file_not_found"))
        self.assertIn("[404]", str(cm.exception))
        with self.assertRaises(builtins.FileExistsError):
            self.f.make_dir("/d")
        ST.files["/a"] = b""
        with self.assertRaises(sistemo.PreconditionFailedError):
            self.f.write("/a", b"x", if_absent=True)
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

    def tmp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        return d

    def small_parts(self, n=100):
        old, files_mod._WRITE_PART = files_mod._WRITE_PART, n
        self.addCleanup(setattr, files_mod, "_WRITE_PART", old)

    def test_upload_and_download_stream_with_progress(self):
        self.small_parts()
        d, seen = self.tmp(), []
        for n in (0, 100, 2501):
            data = os.urandom(n)
            src = os.path.join(d, "src")
            with open(src, "wb") as f:
                f.write(data)
            seen.clear()
            self.assertEqual(self.f.upload(src, "/a", on_progress=lambda s, t: seen.append((s, t))).size, n)
            self.assertEqual((ST.files["/a"], seen[-1]), (data, (n, n)))
            self.assertEqual(self.f.download("/a", os.path.join(d, "dst")), hashlib.sha256(data).hexdigest())
            with open(os.path.join(d, "dst"), "rb") as f:
                self.assertEqual(f.read(), data)
        self.assertEqual(sorted(os.listdir(d)), ["dst", "src"])

    def test_a_stopped_upload_resumes_where_it_was(self):
        self.small_parts()
        src = os.path.join(self.tmp(), "src")
        data = os.urandom(450)
        with open(src, "wb") as f:
            f.write(data)
        stop = threading.Event()
        with self.assertRaises(sistemo.TransferCancelled) as cm:
            self.f.upload(src, "/a", cancel=stop, on_progress=lambda s, t: s == 200 and stop.set())
        self.assertEqual(cm.exception.offset, 200)
        self.assertNotIn("/a", ST.files)
        ST.puts.clear()
        ST.fail = [(503, {"code": "unavailable", "detail": "x"})] * 3  # past the client's retries
        with self.assertRaises(sistemo.TransferError) as cm2:
            self.f.upload(src, "/a", resume=cm.exception)
        self.assertEqual(cm2.exception.offset, 200)
        info = self.f.upload(src, "/a", resume=cm2.exception)
        self.assertEqual((ST.files["/a"], info.sha256), (data, hashlib.sha256(data).hexdigest()))
        self.assertEqual({p["offset"] for p in ST.puts}, {"200", "300", "400"})  # nothing sent twice from 0
        self.assertEqual(len({p["upload_id"] for p in ST.puts}), 1)
        ST.fail = [(409, {"code": "machine_disk_full", "detail": "x"})]
        with self.assertRaises(sistemo.NotEnoughSpaceError):  # an answer, not an interruption
            self.f.upload(src, "/b")

    # --- parts at once ---

    def at_once(self, **kw):
        for name, v in {"PARALLEL_FROM": 300, "MIN_PART": 100, "MAX_PART": 100, "BACK_OFF": 0.05}.items():
            self.addCleanup(setattr, upload_mod, name, getattr(upload_mod, name))
            setattr(upload_mod, name, v)
        ST.parallel = Parallel(**kw)
        return ST.parallel

    def src(self, n):
        src = os.path.join(self.tmp(), "src")
        data = os.urandom(n)
        with open(src, "wb") as f:
            f.write(data)
        return src, data

    def no_helpers_left(self):
        deadline = time.monotonic() + 5
        while [t for t in threading.enumerate() if t.name == "sistemo-upload"]:
            self.assertLess(time.monotonic(), deadline, "a helper never ended")
            time.sleep(0.01)
        self.assertEqual(upload_mod._extra._value, 7)

    def test_parts_go_at_once_when_the_sandbox_takes_them(self):
        p = self.at_once()
        src, data = self.src(3050)
        seen = []
        info = self.f.upload(src, "/a", on_progress=lambda s, t: seen.append((s, threading.current_thread().name)))
        self.assertEqual((ST.files["/a"], info.sha256), (data, hashlib.sha256(data).hexdigest()))
        self.assertGreater(p.most, 4)
        self.assertLessEqual(p.most, 8)
        self.assertEqual([s for s, _ in seen], sorted({s for s, _ in seen}))
        self.assertEqual(seen[-1][0], 3050)
        self.assertEqual({n for _, n in seen}, {threading.current_thread().name})
        self.assertEqual((ST.puts[0]["offset"], ST.puts[0]["n"], ST.puts[0].get("final")), ("0", 0, None))
        self.assertEqual([x["n"] for x in ST.puts if x.get("final")], [0])  # last, and after every part
        self.assertTrue(ST.puts[-1].get("final"))
        self.no_helpers_left()
        ST.puts.clear()
        p.ranges.clear()
        self.f.write("/b", data)
        self.assertEqual(ST.files["/b"], data)
        self.no_helpers_left()

    def test_a_sandbox_that_needs_the_parts_in_order_gets_them_in_order(self):
        self.at_once()
        ST.parallel = None  # its answers do not say "parallel"
        self.small_parts()
        src, data = self.src(450)
        self.f.upload(src, "/a")
        self.assertEqual(ST.files["/a"], data)
        self.assertEqual([(x["offset"], x["n"]) for x in ST.puts],
                         [("0", 0), ("0", 100), ("100", 100), ("200", 100), ("300", 100), ("400", 50)])

    def test_too_many_at_once_slows_the_upload_and_does_not_fail_it(self):
        p = self.at_once(at_once=2)
        src, data = self.src(3000)
        self.f.upload(src, "/a")
        self.assertEqual(ST.files["/a"], data)
        self.assertGreater(p.limited, 0)
        self.no_helpers_left()

    def test_many_uploads_share_the_extra_connections(self):
        p = self.at_once()
        data = os.urandom(1200)
        errs = []

        def one(i):
            try:
                self.f.write(f"/{i}", data)
            except Exception as e:
                errs.append(e)
            finally:
                self.c.close()

        each: dict[str, Parallel] = {}

        def put(h, q, body):  # one set of ranges per upload, one count of what runs
            with p.lock:
                mine = each.setdefault(q["upload_id"], Parallel())
                p.running += 1
                p.most = max(p.most, p.running)
            try:
                mine.put(h, q, body)
            finally:
                with p.lock:
                    p.running -= 1

        p.put = put
        ts = [threading.Thread(target=one, args=(i,)) for i in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        self.assertEqual({ST.files[f"/{i}"] for i in range(6)}, {data})
        self.assertLessEqual(p.most, 6 + 7)
        self.no_helpers_left()

    def test_a_connection_that_fails_costs_nothing_but_time(self):
        p = self.at_once()
        real, failed = self.c.request, []

        def request(*a, **kw):
            if threading.current_thread().name == "sistemo-upload":
                # A helper never sits in a queue that the uploads themselves are in.
                self.assertEqual(kw["_rate_limit_wait"], 0)
                if len(failed) == 3:
                    return real(*a, **kw)
                failed.append(a[1])
                raise sistemo.SistemoError("connection error: reset")
            return real(*a, **kw)

        src, data = self.src(3000)
        with mock.patch.object(self.c, "request", request):
            self.f.upload(src, "/a")
        self.assertEqual((ST.files["/a"], len(failed)), (data, 3))
        p.drop = {700: 1, 1500: 1}  # a real one, which the client repeats itself
        p.ranges.clear()
        self.f.upload(src, "/b")
        self.assertEqual((ST.files["/b"], p.drop), (data, {700: 0, 1500: 0}))
        self.no_helpers_left()

    def test_an_upload_at_once_stops_and_resumes(self):
        p = self.at_once()
        p.refuse = {900: (503, "unavailable")}
        p.slow = {800: 0.2, 900: 0.4}  # 800 lands when much of what follows 900 has, and before 900 fails
        src, data = self.src(3000)
        with self.assertRaises(sistemo.TransferError) as cm:
            self.f.upload(src, "/a")
        # ⚠ Never past a missing part, whatever arrived after it. Lower is possible:
        # a part before it may still be on its way.
        self.assertTrue(0 < cm.exception.offset <= 900, cm.exception.offset)
        self.assertNotIn("/a", ST.files)
        self.no_helpers_left()
        p.refuse = {}
        ST.puts.clear()
        info = self.f.upload(src, "/a", resume=cm.exception)
        self.assertEqual((ST.files["/a"], info.sha256), (data, hashlib.sha256(data).hexdigest()))
        self.assertEqual(min(int(x["offset"]) for x in ST.puts), cm.exception.offset)
        self.no_helpers_left()

    def test_a_refusal_ends_an_upload_at_once(self):
        p = self.at_once()
        p.refuse = {900: (409, "machine_disk_full")}
        src, _ = self.src(20000)
        with self.assertRaises(sistemo.NotEnoughSpaceError):
            self.f.upload(src, "/a")
        self.no_helpers_left()
        self.assertLess(len(ST.puts), 60)  # it did not send the rest

    def test_cancel_and_a_changed_source_stop_every_connection(self):
        self.at_once()
        src, _ = self.src(20000)
        stop = threading.Event()
        with self.assertRaises(sistemo.TransferCancelled) as cm:
            self.f.upload(src, "/a", cancel=stop, on_progress=lambda s, t: s >= 1000 and stop.set())
        self.assertGreater(cm.exception.offset, 0)
        self.no_helpers_left()
        upload_mod.MIN_PART = upload_mod.MAX_PART = 20_000  # a file larger than Python reads ahead
        src, _ = self.src(800_000)
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.upload(src, "/b", on_progress=lambda s, t: os.truncate(src, 1500))
        self.assertNotIn("/b", ST.files)
        self.no_helpers_left()

    def test_a_source_that_fails_once_is_not_read_on(self):
        self.at_once()
        for who in ("sistemo-upload", threading.current_thread().name):
            failed = []

            def read(n):
                time.sleep(0.002)
                if threading.current_thread().name == who and not failed:
                    failed.append(n)
                    raise OSError("read error")
                return b"x" * n

            def put(offset, data, final, **options):
                time.sleep(0.01)
                self.assertFalse(final)
                return {"parallel": True}

            with self.assertRaises(OSError):
                upload_mod.Upload(self.c, put, read, 0, 20000, 100).run()
            self.no_helpers_left()

    def test_parts_stay_small_on_a_slow_connection(self):
        self.at_once(delay=0.1)
        upload_mod.MAX_PART, upload_mod.PART_SECONDS = 800, 0.1
        src, _ = self.src(3000)
        self.f.upload(src, "/slow")
        self.assertLessEqual(max(x["n"] for x in ST.puts), 110)
        ST.parallel = Parallel(delay=0)
        ST.puts.clear()
        src, data = self.src(9000)
        self.f.upload(src, "/fast")
        self.assertEqual(ST.files["/fast"], data)
        self.assertGreater(max(x["n"] for x in ST.puts), 110)

    def test_a_failed_download_leaves_the_old_file(self):
        d = self.tmp()
        dst = os.path.join(d, "dst")
        with open(dst, "w") as f:
            f.write("old")
        ST.files["/a"] = b"x" * 3 * PAGE
        ST.change_every_read = True
        with self.assertRaises(sistemo.FileChangedError):
            self.f.download("/a", dst)
        ST.change_every_read = False
        with self.assertRaises(sistemo.FileIntegrityError):
            self.f.download("/a", dst, expected_sha256="0" * 64)
        stop = threading.Event()
        with self.assertRaises(sistemo.TransferCancelled):
            self.f.download("/a", dst, cancel=stop, on_progress=lambda *_: stop.set())
        with open(dst) as f:
            self.assertEqual(f.read(), "old")
        self.assertEqual(os.listdir(d), ["dst"])

    def test_batches_are_split_and_complete(self):
        r = self.f.write_files([{"path": f"/{i}", "data": bytes([i])} for i in range(250)])
        self.assertTrue(all(x.ok for x in r) and len(r) == 250)
        self.assertEqual([len(b) for b in ST.batches], [100, 100, 50])
        ST.batches.clear()
        self.f.write_files([{"path": "/x", "data": b"a" * (3 << 20)}, {"path": "/y", "data": b"b" * (2 << 20)}])
        self.assertEqual([len(b) for b in ST.batches], [1, 1])
        got = self.f.read_files([f"/{i}" for i in range(250)] + ["/none"])
        self.assertEqual([x.data for x in got[:250]], [bytes([i]) for i in range(250)])
        self.assertEqual((got[250].ok, got[250].code, got[250].data), (False, "file_not_found", None))
        # Files that only lacked room are asked for again; one that never fits is reported.
        ST.batch_room = 10
        for i in range(4):
            ST.files[f"/r{i}"] = bytes([i]) * 6
        ST.files["/huge"] = b"h" * 11
        got = self.f.read_files(["/r0", "/r1", "/huge", "/r2", "/r3"])
        self.assertEqual([x.ok for x in got], [True, True, False, True, True])
        self.assertEqual(got[2].code, "file_too_large")
        self.assertEqual((self.f.write_files([]), self.f.read_files([])), ([], []))
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.write_files([{"path": "/x", "data": b"a" * ((4 << 20) + 1)}])

    def fake_run(self, root):
        """Run the sandbox's tar here, on the mock's files, under root."""

        def run(script, timeout=0):
            script = script.replace("/var/tmp/", root + "/")
            for p, data in list(ST.files.items()):
                if p.startswith("/var/tmp/"):
                    with open(p.replace("/var/tmp", root), "wb") as f:
                        f.write(data)
            r = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
            for n in os.listdir(root):
                if n.startswith(".sistemo-"):
                    with open(os.path.join(root, n), "rb") as f:
                        ST.files["/var/tmp/" + n] = f.read()
                    os.unlink(os.path.join(root, n))
            return sistemo.ExecResult(r.returncode, r.stdout, r.stderr)

        self.sb.run = run

    def test_directories_round_trip(self):
        src, remote, dst = self.tmp(), self.tmp(), self.tmp()
        self.fake_run(remote)
        os.makedirs(os.path.join(src, "sub dir/x"))
        with open(os.path.join(src, "sub dir/é 'q'"), "wb") as f:
            f.write(b"\x00\xff")
        os.symlink("sub dir", os.path.join(src, "link"))
        there = os.path.join(remote, "it's here")
        self.f.upload_dir(src, there)
        self.f.download_dir(there, os.path.join(dst, "out"))
        with open(os.path.join(dst, "out/link/é 'q'"), "rb") as f:
            self.assertEqual(f.read(), b"\x00\xff")
        self.assertFalse([p for p in ST.files if p.startswith("/var/tmp/")], "the archive was left in the sandbox")
        with self.assertRaises(sistemo.SistemoError):
            self.f.download_dir(remote + "/nope", dst)
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.upload_dir(src + "/nope", there)

    def test_a_hostile_archive_cannot_write_outside(self):
        for name, link in (("../evil", None), ("esc", "../.."), ("dev", "chr")):
            base = self.tmp()
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                m = tarfile.TarInfo(name)
                if link == "chr":
                    m.type = tarfile.CHRTYPE
                elif link:
                    m.type, m.linkname = tarfile.SYMTYPE, link
                tar.addfile(m)
                if link and link != "chr":
                    tar.addfile(tarfile.TarInfo("esc/evil"))

            def run(script, timeout=0, data=buf.getvalue()):
                ST.files[script.split()[2]] = data
                return sistemo.ExecResult(0, "", "")

            self.sb.run = run
            with self.assertRaises(sistemo.SistemoError, msg=name):
                self.f.download_dir("/d", os.path.join(base, "a/b"))
            self.assertFalse([f for _, _, fs in os.walk(base) for f in fs], name)
            # 0.4.1: and no directory it made either (audit run 27: an empty one stayed).
            self.assertEqual(os.listdir(base), [], name)

    def serve_archive(self, data):
        def run(script, timeout=0):
            ST.files[script.split()[2]] = data
            return sistemo.ExecResult(0, "", "")

        self.sb.run = run

    def test_an_archive_bomb_is_refused_before_anything_is_written(self):
        base = self.tmp()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            m = tarfile.TarInfo("zeros")
            m.size = 64 << 20
            tar.addfile(m, io.BytesIO(bytes(64 << 20)))
        self.serve_archive(buf.getvalue())
        old, files_mod._DIR_ENTRIES = files_mod._DIR_ENTRIES, 10
        self.addCleanup(setattr, files_mod, "_DIR_ENTRIES", old)
        with self.assertRaises(sistemo.SistemoError):
            self.f.download_dir("/d", os.path.join(base, "out"), max_bytes=32 << 20)
        many = io.BytesIO()
        with tarfile.open(fileobj=many, mode="w:gz") as tar:
            for i in range(11):
                tar.addfile(tarfile.TarInfo(str(i)))
        for data in (many.getvalue(), b"not a tar", buf.getvalue()[:-100]):
            self.serve_archive(data)
            with self.assertRaises(sistemo.SistemoError):
                self.f.download_dir("/d", os.path.join(base, "out"))
        self.assertEqual(os.listdir(base), [])

    def test_a_refused_archive_leaves_an_existing_directory_as_it_was(self):
        # A good member first, a bad one last: the data filter's verdict is taken
        # on every member before anything is written, so not even the good one lands.
        base = self.tmp()
        out = os.path.join(base, "out")
        os.makedirs(out)
        with open(os.path.join(out, "mine"), "w") as f:
            f.write("keep")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            good = tarfile.TarInfo("good.txt")
            good.size = 2
            tar.addfile(good, io.BytesIO(b"ok"))
            bad = tarfile.TarInfo("evil")
            bad.type, bad.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(bad)
        self.serve_archive(buf.getvalue())
        with self.assertRaises(sistemo.SistemoError):
            self.f.download_dir("/d", out)
        self.assertEqual(sorted(os.listdir(out)), ["mine"])
        with open(os.path.join(out, "mine")) as f:
            self.assertEqual(f.read(), "keep")
        # Counter-guard: a clean archive still lands.
        clean = io.BytesIO()
        with tarfile.open(fileobj=clean, mode="w:gz") as tar:
            tar.addfile(good, io.BytesIO(b"ok"))
        self.serve_archive(clean.getvalue())
        self.f.download_dir("/d", os.path.join(base, "fresh"))
        self.assertEqual(os.listdir(os.path.join(base, "fresh")), ["good.txt"])

    def test_a_failure_while_unpacking_removes_the_directory_it_made(self):
        # After every member passed the checks the write itself can still fail
        # (a full disk): the directory this call made goes with it.
        base = self.tmp()
        clean = io.BytesIO()
        with tarfile.open(fileobj=clean, mode="w:gz") as tar:
            m = tarfile.TarInfo("a.txt")
            m.size = 1
            tar.addfile(m, io.BytesIO(b"a"))
        self.serve_archive(clean.getvalue())
        real = tarfile.TarFile.extractall

        def half_then_full(tf, path, *a, **kw):
            with open(os.path.join(path, "partial"), "w") as f:
                f.write("x")
            raise OSError(28, "No space left on device")

        tarfile.TarFile.extractall = half_then_full
        self.addCleanup(setattr, tarfile.TarFile, "extractall", real)
        with self.assertRaises(OSError):
            self.f.download_dir("/d", os.path.join(base, "new"))
        self.assertEqual(os.listdir(base), [])

    def test_missing_parents_are_created(self):
        ST.missing_dir = "/new/"
        self.f.write("/new/deep/a", b"1")
        self.assertEqual((ST.files["/new/deep/a"], ST.dirs), (b"1", {"/new/deep"}))
        ST.missing_dir, src = "/up/", os.path.join(self.tmp(), "s")
        with open(src, "w") as f:
            f.write("x")
        self.f.upload(src, "/up/s")
        ST.missing_dir = "/many/"
        r = self.f.write_files([{"path": "/ok", "data": "é"}, {"path": "/many/a", "data": b"a"}, {"path": "/many/b", "data": b"b"}])
        self.assertEqual(([x.path for x in r], all(x.ok for x in r)), (["/ok", "/many/a", "/many/b"], True))
        self.assertEqual((ST.files["/ok"], ST.files["/many/b"]), ("é".encode(), b"b"))
        with self.assertRaises(builtins.FileNotFoundError):  # nothing to create: the error stands
            ST.missing_dir = "r"
            self.f.write("relative", b"")

    def test_make_dir(self):
        self.assertTrue(self.f.make_dir("/x/y"))
        self.assertFalse(self.f.make_dir("/x/y"))
        ST.files["/file"] = b""
        with self.assertRaises(builtins.FileExistsError):
            self.f.make_dir("/file")

    def test_text_is_never_repaired(self):
        self.f.write("/bin", b"\xff\x00")
        with self.assertRaises(sistemo.FileEncodingError) as cm:
            self.f.read("/bin")
        # 0.4.1: the JS SDK's error, and still the UnicodeDecodeError (a ValueError) it was.
        self.assertIsInstance(cm.exception, UnicodeDecodeError)
        self.assertIsInstance(cm.exception, sistemo.SistemoError)
        self.assertIn('format="bytes"', str(cm.exception))
        self.assertEqual((cm.exception.path, cm.exception.start), ("/bin", 0))
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.read("/bin", format="stream")

    def test_signed_urls(self):
        self.assertEqual(self.f.download_url("/a"), "http://x/download/a")
        self.assertEqual(self.f.upload_url("/a", expires_in=5), "http://x/upload/a")
        with mock.patch.object(self.f._sb._client, "request", return_value={"url": "u"}) as req:
            self.f.download_url("/a")
            self.assertNotIn("if_sha256", req.call_args[0][2])  # an older API refuses unknown fields
            self.f.download_url("/a", if_sha256="ab")
            self.assertEqual(req.call_args[0][2]["if_sha256"], "ab")

    def test_bad_arguments_send_nothing(self):
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.write("/a", 5)
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.write("/a", b"x", if_sha256="")
        with self.assertRaises(sistemo.InvalidArgumentError):
            self.f.write("/\udcff", b"x")
        self.assertEqual(ST.puts, [])


if __name__ == "__main__":
    unittest.main()
