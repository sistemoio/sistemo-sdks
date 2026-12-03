"""Async exec tests for the Python SDK, against a local mock control plane.

Run from sdk/python:

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from sistemo import Sandbox
import sistemo.sandbox as sandbox_mod
from sistemo.errors import (
    AsyncExecUnsupportedError,
    ExecStartUnconfirmed,
    GoneError,
    api_error,
)
from sistemo.jobs import Job, JobTimeout

# The scenario each test asks the mock server to play.
SCENE: dict = {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a):  # silence
        pass

    def _send(self, status: int, payload: dict):
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = {}
        if raw:
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {}
        if self.path.endswith("/execs"):
            SCENE.setdefault("starts", []).append(body.get("exec_id"))
            SCENE.setdefault("start_bodies", []).append(body)
            if SCENE.get("start_drop"):
                # The POST arrived and the reply is lost: close without answering.
                self.close_connection = True
                self.connection.shutdown(2)
                return None
            if SCENE.get("start_raw"):
                # A proxy's answer: not JSON, not the API's error shape.
                status, raw_body = SCENE["start_raw"]
                self.send_response(status)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(raw_body)))
                self.end_headers()
                self.wfile.write(raw_body)
                return None
            if SCENE.get("start_status"):
                return self._send(SCENE["start_status"], SCENE.get("start_body", {}))
            rec = dict(SCENE["job"])
            if body.get("exec_id"):
                rec["exec_id"] = body["exec_id"]
            return self._send(202, rec)
        return self._send(201, {"id": "m1", "state": "running"})

    def do_DELETE(self):
        return self._send(200, SCENE.get("cancelled", SCENE["job"]))

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.endswith("/output"):
            q = parse_qs(u.query)
            offset = int(q.get("offset", ["0"])[0])
            SCENE.setdefault("limits", []).append(q.get("limit", [""])[0])
            return self._send(200, next_page(offset))
        if "/execs/" in u.path:
            SCENE.setdefault("gets", []).append(u.path)
            rec = SCENE["get_job"] if "get_job" in SCENE else SCENE["job"]
            return self._send(200, rec)
        if u.path.endswith("/execs"):
            return self._send(200, {"execs": [SCENE["job"]]})
        return self._send(200, SCENE["job"])


def next_page(offset: int) -> dict:
    """Serve the scripted output pages, then whatever the scene says comes next."""
    pages = SCENE.get("pages", [])
    for p in pages:
        if p["offset"] == offset:
            return p
    return {"stream": "stdout", "offset": offset, "next_offset": offset, "data": "", "eof": True}


def page(offset: int, data: bytes, eof: bool = False) -> dict:
    return {
        "stream": "stdout",
        "offset": offset,
        "next_offset": offset + len(data),
        "data": base64.b64encode(data).decode(),
        "eof": eof,
    }


def job_rec(state="running", exit_code=None, **kw) -> dict:
    rec = {
        "exec_id": "11111111-2222-3333-4444-555555555555",
        "machine_id": "m1",
        "state": state,
        "exit_code": exit_code,
        "stdout_bytes": 0,
        "stderr_bytes": 0,
        "truncated": False,
    }
    rec.update(kw)
    return rec


class AsyncExecTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        SCENE.clear()
        SCENE["job"] = job_rec()
        sandbox_mod._START_LOOKUP_SECONDS = 0.0
        sandbox_mod._START_LOOKUP_INTERVAL = 0.0

    def sandbox(self) -> Sandbox:
        return Sandbox(api_key="sk_live_test", base_url=self.base)

    # ── the exit-code contract ──────────────────────────────────────

    def test_running_job_has_no_exit_code(self):
        """⚠ None, never 0. A zero here reads as 'the command succeeded'."""
        j = Job(self.sandbox(), job_rec("running"))
        self.assertIsNone(j.exit_code)
        self.assertFalse(j.done)
        self.assertFalse(j.ok)

    def test_lost_is_not_failed_and_is_never_ok(self):
        """⚠ `lost` means we cannot say it ran OR that it did not."""
        j = Job(self.sandbox(), job_rec("lost"))
        self.assertTrue(j.done)
        self.assertTrue(j.lost)
        self.assertIsNone(j.exit_code)
        self.assertFalse(j.ok, "a lost job must never report ok — we do not know that it worked")

    def test_run_lost_is_not_a_minus_one_exit(self):
        """⚠ run() maps a null exit to -1; lost is what carries 'we cannot say'."""
        SCENE["job"] = job_rec("lost")
        SCENE["pages"] = [page(0, b"", eof=True)]
        r = self.sandbox().run("whatever")
        self.assertTrue(r.lost)
        self.assertEqual(r.exit_code, -1)
        self.assertFalse(r.ok)

    def test_run_genuine_minus_one_is_not_lost(self):
        SCENE["job"] = job_rec("failed", -1)
        SCENE["pages"] = [page(0, b"", eof=True)]
        r = self.sandbox().run("whatever")
        self.assertFalse(r.lost)
        self.assertEqual(r.exit_code, -1)
        self.assertFalse(r.ok)

    def test_oom_killed_reaches_the_job_and_run(self):
        """The API says why a command died of memory; both surfaces must carry it."""
        SCENE["job"] = job_rec("failed", 137, oom_killed=True)
        SCENE["pages"] = [page(0, b"", eof=True)]
        self.assertTrue(Job(self.sandbox(), SCENE["job"]).oom_killed)
        r = self.sandbox().run("whatever")
        self.assertTrue(r.oom_killed)
        self.assertEqual(r.exit_code, 137)
        SCENE["job"] = job_rec("failed", 137)
        self.assertFalse(self.sandbox().run("whatever").oom_killed, "a plain 137 is not an OOM kill")

    def test_failed_job_is_done_but_not_ok(self):
        j = Job(self.sandbox(), job_rec("failed", 7))
        self.assertTrue(j.done)
        self.assertFalse(j.ok)
        self.assertEqual(j.exit_code, 7)

    def test_succeeded_job_is_ok(self):
        j = Job(self.sandbox(), job_rec("succeeded", 0))
        self.assertTrue(j.ok)

    # ── streaming ───────────────────────────────────────────────────

    def test_multibyte_character_split_across_pages(self):
        """⚠ The trap this SDK exists to hide.

        '€' is three bytes. Split it across two pages and a decoder that treats
        each page on its own produces two replacement characters instead of one
        euro sign — rare enough to survive testing, common enough to corrupt
        real logs.
        """
        euro = "€".encode()  # b'\xe2\x82\xac'
        SCENE["pages"] = [
            page(0, b"cost: " + euro[:1]),
            page(7, euro[1:] + b"9\n", eof=True),
        ]
        SCENE["job"] = job_rec("succeeded", 0)
        j = Job(self.sandbox(), SCENE["job"])
        self.assertEqual("".join(j.stream(poll_interval=0)), "cost: €9\n")

    def test_empty_page_from_a_running_job_is_not_the_end(self):
        """⚠ Stop on eof, never on an empty page."""
        SCENE["pages"] = [
            page(0, b"start\n"),
            # Nothing new yet — the job is thinking. eof is False.
            {"stream": "stdout", "offset": 6, "next_offset": 6, "data": "", "eof": False},
        ]
        SCENE["job"] = job_rec("running")
        j = Job(self.sandbox(), SCENE["job"])

        got = []
        with self.assertRaises(JobTimeout):
            for chunk in j.stream(poll_interval=0.01, timeout=0.3):
                got.append(chunk)
        self.assertEqual("".join(got), "start\n")

    def test_binary_output_survives(self):
        raw = bytes([0x89, 0x50, 0x4E, 0x47, 0x00, 0xFF, 0xFE])
        SCENE["pages"] = [page(0, raw, eof=True)]
        SCENE["job"] = job_rec("succeeded", 0)
        j = Job(self.sandbox(), SCENE["job"])
        self.assertEqual(b"".join(j.stream_bytes(poll_interval=0)), raw)

    def test_output_is_read_in_the_largest_pages(self):
        """At 64 KiB a page, 32 MiB of output took 512 requests and over a minute."""
        SCENE["pages"] = [page(0, b"x", eof=True)]
        SCENE["job"] = job_rec("succeeded", 0)
        j = Job(self.sandbox(), SCENE["job"])
        self.assertEqual(j.output(), b"x")
        self.assertEqual(b"".join(j.stream_bytes(poll_interval=0)), b"x")
        self.assertEqual(set(SCENE["limits"]), {"1048576"})
        SCENE["limits"].clear()
        list(j.stream_bytes(poll_interval=0, limit=10))
        self.assertEqual(set(SCENE["limits"]), {"10"})

    # ── start semantics ─────────────────────────────────────────────

    def test_start_mints_an_exec_id(self):
        """⚠ Without a caller-minted id, a lost start response is unrecoverable."""
        sb = self.sandbox()
        job = sb.start("echo hi")
        keys = [k for k in SCENE.get("starts", []) if k]
        self.assertTrue(keys, "start() sent no exec_id")
        self.assertEqual(job.id, keys[0])

    def test_start_reused_exec_id_raises(self):
        """⚠ A reused exec_id is an error, never the old job (audit AF2, 0.2.4).

        The POST is sent once, so a 409 means the caller reused the id; returning
        the existing job silently dropped the new command.
        """
        from sistemo.errors import APIError

        for code in ("exec_id_in_use", "conflict", None):
            with self.subTest(code=code):
                SCENE.clear()
                SCENE["start_status"] = 409
                SCENE["start_body"] = {"code": code, "detail": "exec_id already exists"}
                SCENE["job"] = job_rec("running")
                sb = self.sandbox()
                with self.assertRaises(APIError) as cm:
                    sb.start("echo B", exec_id=SCENE["job"]["exec_id"])
                self.assertEqual(cm.exception.status, 409)
                self.assertFalse(SCENE.get("gets"), "must not look the old job up")
                self.assertEqual(len(SCENE.get("starts", [])), 1)

    def test_a_409_on_an_id_the_sdk_minted_is_that_job(self):
        """A fresh SDK-minted UUID cannot belong to anyone else: a 409 for it is
        this start, delivered twice. Return the job; never report a running
        command as a failure. (A caller-chosen id still raises — see above.)"""
        SCENE["start_status"] = 409
        SCENE["start_body"] = {"code": "exec_id_in_use", "detail": "exec_id already exists"}
        SCENE["job"] = job_rec("running")
        sb = self.sandbox()
        job = sb.start("echo hi")
        self.assertEqual(job.state, "running")
        self.assertTrue(SCENE.get("gets"), "must look the job up")
        self.assertEqual(len(SCENE.get("starts", [])), 1, "must never re-POST")

    def test_a_proxy_5xx_on_start_is_looked_up_not_raised(self):
        """⚠ A 502/504 from the edge after the guest accepted the command is not
        an answer about the command. run() used to raise a plain APIError and
        the id it minted was lost, so a caller retrying run() ran the script
        twice. It must find the job by the minted id, and never re-POST."""
        for status in (502, 504, 520, 524):
            with self.subTest(status=status):
                SCENE.clear()
                SCENE["start_raw"] = (status, b"<html><body>Bad gateway</body></html>")
                SCENE["job"] = job_rec("succeeded", 0)
                SCENE["pages"] = [page(0, b"ok\n", True)]
                sb = self.sandbox()
                r = sb.run("echo hi")
                self.assertEqual(r.exit_code, 0)
                self.assertEqual(r.stdout, "ok\n")
                self.assertTrue(SCENE.get("gets"), "must look the minted id up")
                self.assertEqual(len(SCENE.get("starts", [])), 1, "must never re-POST")

    def test_a_proxy_5xx_on_a_caller_chosen_id_says_it_may_be_running(self):
        """A caller-chosen id may be one they reused, so the SDK does not look it
        up — but it must say the command may be running, with the id."""
        SCENE["start_raw"] = (502, b"<html>Bad gateway</html>")
        sb = self.sandbox()
        with self.assertRaises(ExecStartUnconfirmed) as cm:
            sb.start("./deploy.sh", exec_id="my-id-1")
        self.assertEqual(cm.exception.exec_id, "my-id-1")
        self.assertFalse(SCENE.get("gets"))
        self.assertEqual(len(SCENE.get("starts", [])), 1)

    def test_the_apis_own_5xx_is_still_an_answer(self):
        """Counter-guard: a 5xx in the API's JSON error shape (no_host_available,
        an old guest's 501) is a definite refusal and is raised, not looked up."""
        for status, body, cls in (
            (503, {"code": "no_host_available", "detail": "no host"}, None),
            (500, {"code": "internal_error", "detail": "boom"}, None),
            (501, {"detail": "async exec is not available"}, AsyncExecUnsupportedError),
        ):
            with self.subTest(status=status):
                SCENE.clear()
                SCENE["job"] = job_rec("running")
                SCENE["start_status"] = status
                SCENE["start_body"] = body
                sb = self.sandbox()
                with self.assertRaises(cls or Exception) as cm:
                    sb.start("x")
                self.assertNotIsInstance(cm.exception, ExecStartUnconfirmed)
                self.assertFalse(SCENE.get("gets"), "an API answer must not be looked up")

    def test_a_refused_id_is_invalid_argument_never_may_be_running(self):
        """An argument refusal means nothing was sent; it used to fall into the
        dropped-connection branch and come back as ExecStartUnconfirmed."""
        from sistemo.errors import InvalidArgumentError

        sb = self.sandbox()
        sb.id = ".."
        with self.assertRaises(InvalidArgumentError) as cm:
            sb.start("x")
        self.assertNotIsInstance(cm.exception, ExecStartUnconfirmed)
        self.assertFalse(SCENE.get("starts"))

    def test_a_lost_start_with_a_caller_chosen_id_never_returns_an_older_job(self):
        """⚠ A caller-chosen id may already name an older job. After a dropped
        start the SDK looked that id up and returned the OLD finished job as if
        it were this command, which may never have run. It must say the command
        may be running, with the id, and not look it up."""
        SCENE["start_drop"] = True
        SCENE["job"] = job_rec("succeeded", 0, exec_id="caller-chosen-1")
        sb = self.sandbox()
        with self.assertRaises(ExecStartUnconfirmed) as cm:
            sb.start("echo NEW", exec_id="caller-chosen-1")
        self.assertEqual(cm.exception.exec_id, "caller-chosen-1")
        self.assertFalse(SCENE.get("gets"), "must not look a caller-chosen id up")
        self.assertEqual(len(SCENE.get("starts", [])), 1)

    def test_a_lost_start_with_a_minted_id_is_looked_up(self):
        """Counter-guard: an id the SDK minted belongs to nobody else, so the
        lookup is safe and run() recovers the job."""
        SCENE["start_drop"] = True
        SCENE["job"] = job_rec("succeeded", 0)
        SCENE["pages"] = [page(0, b"ok\n", True)]
        sb = self.sandbox()
        r = sb.run("echo hi")
        self.assertEqual(r.exit_code, 0)
        self.assertTrue(SCENE.get("gets"))

    def test_an_empty_exec_id_is_refused_before_sending(self):
        from sistemo.errors import InvalidArgumentError

        sb = self.sandbox()
        with self.assertRaises(InvalidArgumentError):
            sb.start("x", exec_id="")
        self.assertFalse(SCENE.get("starts"))

    def test_start_refused_409s_do_not_get(self):
        from sistemo.errors import (
            DiskFullError,
            MachineNotRunningError,
            OutOfMemoryError,
            ProcessLimitError,
            TooManyExecsError,
        )

        cases = (
            ("too_many_execs", TooManyExecsError),
            ("machine_process_limit", ProcessLimitError),
            ("machine_disk_full", DiskFullError),
            ("machine_out_of_memory", OutOfMemoryError),
            ("machine_not_running", MachineNotRunningError),
        )
        for code, cls in cases:
            with self.subTest(code=code):
                SCENE.clear()
                SCENE["job"] = job_rec("running")
                SCENE["start_status"] = 409
                SCENE["start_body"] = {"code": code, "detail": "x"}
                sb = self.sandbox()
                with self.assertRaises(cls) as cm:
                    sb.start("echo hi")
                self.assertEqual(cm.exception.code, code)
                self.assertFalse(SCENE.get("gets"))

    def test_start_sends_env(self):
        SCENE["job"] = job_rec("running")
        sb = self.sandbox()
        sb.start("echo hi", env={"FOO": "bar"})
        self.assertEqual(SCENE["start_bodies"][0]["env"], {"FOO": "bar"})
        self.assertNotIn("cwd", SCENE["start_bodies"][0])

    def test_run_polls_the_minted_id_when_start_is_unconfirmed(self):
        """⚠ A lost start response is not a failure — run() waits on the id it minted."""
        SCENE["start_status"] = 503
        SCENE["start_body"] = {
            "error": "could not confirm the command started",
            "code": "unavailable",
            "exec_id": "server-said-this",
        }
        SCENE["job"] = job_rec("succeeded", 0)
        SCENE["pages"] = [page(0, b"ok\n", eof=True)]
        sb = self.sandbox()
        r = sb.run("echo hi")
        self.assertEqual(r.exit_code, 0)
        self.assertEqual(r.stdout, "ok\n")
        self.assertEqual(len(SCENE.get("starts", [])), 1)

    def test_unconfirmed_start_keeps_the_exec_id(self):
        """⚠ A 503 here is NOT a failure — the command may be running.

        Losing the id would leave it unaddressable, which is the orphan this
        whole design prevents.
        """
        SCENE["start_status"] = 503
        SCENE["start_body"] = {
            "error": "could not confirm the command started",
            "code": "unavailable",
            "exec_id": "abc-123",
        }
        sb = self.sandbox()
        with self.assertRaises(ExecStartUnconfirmed) as cm:
            sb.start("./deploy.sh")
        self.assertEqual(cm.exception.exec_id, "abc-123")

    def test_plain_503_is_not_an_unconfirmed_start(self):
        """⚠ Only a 503 that NAMES an exec means 'it may be running'."""
        e = api_error(503, "no host available", "no_host_available", {})
        self.assertNotIsInstance(e, ExecStartUnconfirmed)

    def test_old_image_is_not_retryable(self):
        e = api_error(501, "async exec is not available on this guest agent", None, {})
        self.assertIsInstance(e, AsyncExecUnsupportedError)

    def test_reaped_output_is_gone_not_missing(self):
        e = api_error(410, "output no longer retained", "gone", {})
        self.assertIsInstance(e, GoneError)
        self.assertNotIsInstance(e, type(api_error(404, "x")))

    # ── waiting ─────────────────────────────────────────────────────

    def test_wait_polls_before_sleeping(self):
        """POST /execs returns running; the next GET is already succeeded.

        Sleeping first would add a full poll interval to every sb.run() of a
        fast command — hello-world would wait 1s for a 10ms echo.
        """
        SCENE["job"] = job_rec("running")
        SCENE["get_job"] = job_rec("succeeded", 0)
        job = self.sandbox().start("echo hi")
        self.assertEqual(job.state, "running")
        t0 = time.monotonic()
        job.wait(poll_interval=3)
        self.assertEqual(job.state, "succeeded")
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_wait_rechecks_fast_then_backs_off_to_the_interval(self):
        """A fixed 1 s interval made every fast command cost ~1 s (E2B
        comparison, 2026-12-01). Rechecks start at 0.1 s and double up to
        poll_interval, which stays the steady rate for long jobs."""
        from sistemo import jobs as jobs_mod
        j = Job(self.sandbox(), job_rec("running"))
        states = iter(["running"] * 6 + ["succeeded"])
        sleeps: list[float] = []

        def fake_refresh():
            j.state = next(states)
            return j

        orig_sleep = jobs_mod.time.sleep
        j.refresh = fake_refresh  # type: ignore[method-assign]
        jobs_mod.time.sleep = sleeps.append  # type: ignore[assignment]
        try:
            j.wait(poll_interval=1.0)
        finally:
            jobs_mod.time.sleep = orig_sleep
        self.assertEqual(sleeps[:5], [0.1, 0.2, 0.4, 0.8, 1.0])
        self.assertTrue(all(x <= 1.0 for x in sleeps))

    def test_wait_returns_immediately_when_already_terminal(self):
        j = Job(self.sandbox(), job_rec("succeeded", 0))
        self.assertIs(j.wait(timeout=0.01), j)

    def test_wait_timeout_does_not_stop_the_job(self):
        """⚠ JobTimeout is the CLIENT giving up; the job keeps running."""
        SCENE["job"] = job_rec("running")
        j = Job(self.sandbox(), SCENE["job"])
        with self.assertRaises(JobTimeout) as cm:
            j.wait(timeout=0.2, poll_interval=0.05)
        self.assertIn("still running", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
