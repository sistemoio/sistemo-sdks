"""sb.desktop against a local mock of the desktop routes."""

from __future__ import annotations

import base64
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sistemo import (
    APIError,
    Client,
    DesktopActionError,
    DesktopNotRunningError,
    DesktopTakenOverError,
    InvalidArgumentError,
    NoDesktopError,
    RateLimitError,
    Sandbox,
)

PNG = b"\x89PNG-fake"


class State:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.fail_at = None  # index of the action that fails
        self.status = None  # (code, body) to answer instead
        self.control = None  # what status says
        self.starting = 0  # status answers that say the desktop is still starting


ST = State()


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
        if self.path == "/v1/machines" and self.command == "POST":
            return self.out(201, {"id": "m1", "state": "running", "memory_mb": body.get("memory_mb")})
        if self.path == "/v1/machines/m1" and self.command == "GET":
            return self.out(200, {"id": "m1", "state": "running"})
        if self.path in ("/v1/machines/m1/stop", "/v1/machines/m1/start") and self.command == "POST":
            return self.out(200, {"id": "m1", "state": "stopped" if self.path.endswith("stop") else "running"})
        if self.path.startswith("/v1/machines/m1/desktop"):
            if self.command == "GET" and ST.starting > 0:
                ST.starting -= 1
                return self.out(409, {"code": "desktop_not_running", "detail": "starting"})
            if ST.status:
                return self.out(*ST.status)
            if self.path.endswith("/links"):
                port = 6080 if body["mode"] == "view" else 6081
                return self.out(201, {"id": "abcdefghijklmnop", "port": port, "host": f"{port}-abcdefghijklmnop.sistemo.run",
                                      "state": "active", "purpose": f"desktop_{body['mode']}", "url": f"https://{port}-abcdefghijklmnop.sistemo.run/#sp=tok", "token": "tok"})
            if self.path.endswith("/control"):
                return self.out(204)
            acts = body.get("actions") or []
            cur = {"x": 0, "y": 0}
            for a in acts:
                if "x" in a:
                    cur = {"x": a["x"], "y": a["y"]}
            res = {"running": True, "width": 1280, "height": 800, "cursor": cur,
                   "executed": len(acts), "error": None, "screenshot": None, "control": ST.control}
            if ST.fail_at is not None and ST.fail_at < len(acts):
                res["executed"] = ST.fail_at
                res["error"] = {"action": ST.fail_at, "message": f"action {ST.fail_at}: X connection lost"}
            elif body.get("screenshot"):
                res["screenshot"] = {"format": body["screenshot"], "width": 1280, "height": 800,
                                     "data": base64.b64encode(PNG).decode()}
            return self.out(200, res)
        return self.out(404, {"code": "not_found", "detail": "no route"})

    do_GET = do_POST = do_DELETE = handle_any


def desktop_calls():
    return [c for c in ST.calls if "/desktop" in c[1]]


class DesktopTest(unittest.TestCase):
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
        self.sb.desktop._ready = True  # the readiness wait has its own tests below

    # ── the one call ───────────────────────────────────────────────────
    def test_act_sends_the_batch_and_returns_the_result(self):
        r = self.sb.desktop.act([{"type": "click", "x": 5, "y": 6}, {"type": "key", "keys": "Return"}],
                                screenshot="png", region=[0, 0, 640, 400])
        method, path, body = desktop_calls()[-1]
        self.assertEqual((method, path), ("POST", "/v1/machines/m1/desktop/actions"))
        self.assertEqual(body, {"actions": [{"type": "click", "x": 5, "y": 6}, {"type": "key", "keys": "Return"}],
                                "screenshot": "png", "region": [0, 0, 640, 400]})
        self.assertEqual((r.executed, r.cursor, r.error), (2, (5, 6), None))
        self.assertEqual(r.screenshot.data, PNG)
        self.assertNotIn("PNG", repr(r.screenshot))

    def test_a_failed_action_is_a_result_not_an_exception(self):
        ST.fail_at = 1
        r = self.sb.desktop.act([{"type": "move", "x": 1, "y": 1}, {"type": "type", "text": "x"}])
        self.assertEqual((r.executed, r.error.action), (1, 1))

    def test_never_retried(self):
        ST.status = (503, {"code": "unavailable", "detail": "could not confirm the actions ran"})
        with self.assertRaises(APIError):
            self.sb.desktop.act([{"type": "click"}])
        self.assertEqual(len(desktop_calls()), 1, "a desktop call was sent twice")

    def test_errors(self):
        ST.status = (501, {"code": "not_implemented", "detail": "this machine has no desktop"})
        with self.assertRaises(NoDesktopError):
            self.sb.desktop.status()
        ST.status = (409, {"code": "desktop_not_running", "detail": "start it"})
        with self.assertRaises(DesktopNotRunningError):
            self.sb.desktop.act([])
        with self.assertRaises(Exception):
            self.sb.desktop.act({"type": "click"})  # one action, not a list

    # ── helpers ────────────────────────────────────────────────────────
    def test_helpers(self):
        self.assertEqual(self.sb.desktop.screenshot().data, PNG)
        self.sb.desktop.click(10, 20, modifiers=["shift"])
        self.assertEqual(desktop_calls()[-1][2]["actions"],
                         [{"type": "click", "button": "left", "count": 1, "x": 10, "y": 20, "modifiers": ["shift"]}])
        self.sb.desktop.key("ctrl+Enter")
        self.assertEqual(desktop_calls()[-1][2]["actions"], [{"type": "key", "keys": "ctrl+Return", "repeat": 1}])
        self.sb.desktop.scroll(-3)
        self.assertEqual(desktop_calls()[-1][2]["actions"], [{"type": "scroll", "dy": -3}])
        ST.fail_at = 0
        with self.assertRaises(DesktopActionError) as e:
            self.sb.desktop.type("hello")
        self.assertEqual(e.exception.result.error.action, 0)

    def test_open_quotes_the_url(self):
        seen = []

        class R:
            exit_code, stderr = 0, ""

        self.sb.run = lambda script: seen.append(script) or R()
        self.sb.desktop.open("https://example.com/?a=1&b=$(id);rm -rf /")
        self.assertIn("'https://example.com/?a=1&b=$(id);rm -rf /'", seen[0])

    def test_open_without_a_desktop_raises_and_runs_nothing(self):
        # Audit run 28: open() on a machine with no desktop "succeeded" (the
        # ready-wait swallowed the 501 and the browser was only backgrounded).
        ran = []
        self.sb.run = lambda script: ran.append(script)
        self.sb.desktop._ready = False  # a fresh Sandbox
        ST.status = (501, {"code": "not_implemented", "detail": "this machine has no desktop"})
        with self.assertRaises(NoDesktopError):
            self.sb.desktop.open("https://example.com")
        self.assertEqual(ran, [])

    def test_open_script_reports_a_browser_that_cannot_start(self):
        import os
        import subprocess
        import tempfile
        import time
        from sistemo.desktop import _open_script

        def run_with(browser_body):
            d = tempfile.mkdtemp()
            with open(os.path.join(d, "chromium-desktop"), "w") as f:
                f.write("#!/bin/sh\n" + browser_body + "\n")
            os.chmod(os.path.join(d, "chromium-desktop"), 0o755)
            env = dict(os.environ, PATH=d + ":" + os.environ["PATH"])
            t = time.monotonic()
            p = subprocess.run(["sh", "-c", _open_script("https://example.com/")], env=env,
                               capture_output=True, text=True, timeout=10)
            return p.returncode, p.stderr, time.monotonic() - t

        rc, err, _ = run_with('echo "sandbox failed to start" >&2; exit 3')
        self.assertEqual(rc, 3)
        self.assertIn("sandbox failed to start", err)
        rc, _, took = run_with("exit 0")  # handed the URL to the open browser
        self.assertEqual(rc, 0)
        self.assertLess(took, 0.9)
        rc, _, took = run_with("sleep 5")  # started and still running
        self.assertEqual(rc, 0)
        self.assertLess(took, 3)

    def test_open_can_reuse_the_tab(self):
        ran = []

        class R:
            def __init__(self, code, stdout=""):
                self.exit_code, self.stdout, self.stderr = code, stdout, ""

        self.sb.run = lambda script: ran.append(script) or R(0, "640 89\n")
        self.sb.desktop.open("https://example.com/a", new_tab=False)
        self.assertEqual(len(ran), 1)  # focused the window; started no browser
        self.assertIn("windowactivate", ran[0])
        # ⚠ A click on the address bar, never ctrl+l: the page sees a shortcut first,
        # and the start of the URL was typed into it.
        self.assertEqual(desktop_calls()[-1][2]["actions"],
                         [{"type": "click", "x": 640, "y": 89}, {"type": "key", "keys": "ctrl+a"},
                          {"type": "type", "text": "https://example.com/a"},
                          {"type": "key", "keys": "Delete"}, {"type": "key", "keys": "Return"}])
        ST.fail_at = 1
        with self.assertRaises(DesktopActionError):
            self.sb.desktop.open("https://example.com/a", new_tab=False)

        ST.fail_at = None
        ran.clear()  # no browser open yet: start one
        before = len(desktop_calls())
        self.sb.run = lambda script: ran.append(script) or R(1 if "windowactivate" in script else 0)
        self.sb.desktop.open("https://example.com/a", new_tab=False)
        self.assertIn("setsid chromium-desktop https://example.com/a", ran[1])
        self.assertEqual(len(desktop_calls()), before)

    def test_the_address_bar_script_picks_only_a_window_that_has_one(self):
        import os
        import subprocess
        import tempfile
        from sistemo.desktop import _ADDRESS_BAR_SCRIPT

        def run_with(windows):  # id -> (role, state), topmost last
            d = tempfile.mkdtemp()
            cases = "".join(f"{i}) echo 'WM_WINDOW_ROLE(STRING) = \"{r}\"'; echo '_NET_WM_STATE(ATOM) = {s}' ;;\n"
                            for i, (r, s) in windows.items())
            with open(os.path.join(d, "desktop-run"), "w") as f:
                f.write(f"""#!/bin/sh
case "$1 $2" in
  "xdotool search") printf '%s\\n' {" ".join(windows)} ;;
  "xdotool windowactivate") echo "$4" > {d}/front ;;
  xprop*) case "$3" in
{cases}esac ;;
  xwininfo*) echo "  Absolute upper-left X:  100"; echo "  Absolute upper-left Y:  27"; echo "  Width: 1000" ;;
esac
""")
            os.chmod(os.path.join(d, "desktop-run"), 0o755)
            p = subprocess.run(["sh", "-c", _ADDRESS_BAR_SCRIPT], capture_output=True, text=True, timeout=10,
                               env=dict(os.environ, PATH=d + ":" + os.environ["PATH"]))
            front = os.path.join(d, "front")
            return p.returncode, p.stdout.strip(), open(front).read().strip() if os.path.exists(front) else None

        self.assertEqual(run_with({"1": ("browser", "")}), (0, "600 89", "1"))
        self.assertEqual(run_with({"1": ("browser", ""), "2": ("pop-up", "")}), (0, "600 89", "1"))
        self.assertEqual(run_with({"1": ("browser", "_NET_WM_STATE_FULLSCREEN")}), (1, "", None))
        self.assertEqual(run_with({"2": ("pop-up", "")}), (1, "", None))

    def test_a_browser_that_cannot_start_says_so(self):
        class R:
            exit_code, stdout, stderr = 3, "", "sandbox failed to start\n"

        self.sb.run = lambda script: R()
        with self.assertRaises(DesktopActionError) as cm:
            self.sb.desktop.open("https://example.com")
        self.assertEqual(str(cm.exception), "the browser did not start: sandbox failed to start")

    def test_a_failed_screenshot_is_an_error_to_the_model(self):
        # fail_at 0 of an empty batch: the actions ran, the picture did not come.
        real = self.sb.desktop.act
        self.sb.desktop.act = lambda *a, **k: real([{"type": "wait", "duration_ms": 1}])
        out = self.sb.desktop.anthropic([
            {"type": "tool_use", "id": "t1", "name": "zoom", "toolset_name": "computer", "input": {"region": [0, 0, 9000, 10]}},
            {"type": "tool_use", "id": "t2", "name": "left_click", "toolset_name": "computer", "input": {"coordinate": [5, 6]}}])
        self.assertEqual([r.get("is_error") for r in out], [True, True])
        self.assertEqual(out[0]["content"][0]["text"], "no screenshot was returned")

    def test_a_message_of_its_own_is_kept(self):
        from sistemo.desktop import ActionError, DesktopResult

        def text(error, *message):
            return str(DesktopActionError(DesktopResult(True, 0, 0, (0, 0), 0, error, None), *message))

        self.assertEqual(text(None, "mine"), "mine")
        self.assertEqual(text(ActionError(2, "boom"), "mine"), "mine")
        self.assertEqual(text(ActionError(2, "boom")), "action 2 failed: boom")
        self.assertEqual(text(None), "a desktop action failed")

    def test_status_is_not_running_while_the_desktop_starts(self):
        ST.starting = 1
        self.assertFalse(self.sb.desktop.status().running)  # raised DesktopNotRunningError in 0.5.1
        self.assertTrue(self.sb.desktop.status().running)
        ST.status = (501, {"code": "not_implemented", "detail": "this machine has no desktop"})
        with self.assertRaises(NoDesktopError) as cm:
            self.sb.desktop.status()
        self.assertEqual(str(cm.exception), "[501] this machine has no desktop (not_implemented)")
        ST.status = (409, {"code": "machine_not_running", "detail": "machine is stopped"})
        with self.assertRaises(APIError):
            self.sb.desktop.status()

    def test_a_clone_lets_the_api_choose_the_memory(self):
        for kw in ({"snapshot_id": "s"}, {"root_volume_id": "v"}):
            Sandbox(client=self.c, **kw)
            self.assertNotIn("memory_mb", ST.calls[-1][2])
        Sandbox(client=self.c, snapshot_id="s", memory_mb=512)
        self.assertEqual(ST.calls[-1][2]["memory_mb"], 512)

    def test_boot_waits_for_the_desktop_again(self):
        self.sb.desktop.click(1, 1)  # the desktop has been seen running
        self.sb.stop()
        self.sb.boot()
        ST.starting = 2  # the new boot's desktop is still starting
        before = len([c for c in ST.calls if c[0] == "GET"])
        self.sb.desktop.click(1, 1)
        self.assertEqual(len([c for c in ST.calls if c[0] == "GET"]) - before, 3)

    # ── Anthropic ──────────────────────────────────────────────────────
    def test_anthropic_toolset_turn(self):
        blocks = [
            {"type": "tool_use", "id": "t1", "name": "left_click", "toolset_name": "computer", "input": {"coordinate": [5, 6]}},
            {"type": "tool_use", "id": "t2", "name": "type", "toolset_name": "computer", "input": {"text": "hi"}},
            {"type": "tool_use", "id": "t3", "name": "key", "toolset_name": "computer", "input": {"text": "ctrl+Enter"}},
            {"type": "tool_use", "id": "t4", "name": "screenshot", "toolset_name": "computer", "input": {}},
            {"type": "tool_use", "id": "t5", "name": "cursor_position", "toolset_name": "computer", "input": {}},
            {"type": "tool_use", "id": "other", "name": "bash", "input": {"command": "ls"}, "toolset_name": "shell"},
        ]
        out = self.sb.desktop.anthropic(blocks)
        self.assertEqual([r["tool_use_id"] for r in out], ["t1", "t2", "t3", "t4", "t5"])
        self.assertTrue(all(r["toolset_name"] == "computer" for r in out))
        self.assertEqual(out[3]["content"][0]["source"]["data"], base64.b64encode(PNG).decode())
        self.assertEqual(out[4]["content"][0]["text"], "X=0, Y=0")
        calls = desktop_calls()
        self.assertEqual(len(calls), 2, "one call up to the screenshot, one for the rest")
        self.assertEqual(calls[0][2]["actions"], [
            {"type": "click", "button": "left", "count": 1, "x": 5, "y": 6},
            {"type": "type", "text": "hi"},
            {"type": "key", "keys": "ctrl+Return"},
        ])
        self.assertEqual(calls[0][2]["screenshot"], "png")

    def test_anthropic_stops_at_the_first_failure_and_answers_every_block(self):
        ST.fail_at = 1
        blocks = [
            {"id": "a", "name": "mouse_move", "toolset_name": "computer", "input": {"coordinate": [1, 1]}},
            {"id": "b", "name": "type", "toolset_name": "computer", "input": {"text": "x"}},
            {"id": "c", "name": "key", "toolset_name": "computer", "input": {"text": "Return"}},
            {"id": "d", "name": "screenshot", "toolset_name": "computer", "input": {}},
        ]
        out = self.sb.desktop.anthropic(blocks)
        self.assertEqual([r["tool_use_id"] for r in out], ["a", "b", "c", "d"])
        self.assertNotIn("is_error", out[0])
        self.assertTrue(out[1]["is_error"])
        self.assertIn("X connection lost", out[1]["content"][0]["text"])
        for r in out[2:]:
            self.assertTrue(r["is_error"])
            self.assertIn("Not executed", r["content"][0]["text"])

    def test_anthropic_skips_everything_but_computer_calls(self):
        out = self.sb.desktop.anthropic([
            {"type": "thinking", "thinking": ""},
            {"type": "text", "text": "Clicking the button."},
            {"type": "tool_use", "id": "mine", "name": "lookup", "input": {"q": "x"}},
            {"type": "tool_use", "id": "t1", "name": "left_click", "toolset_name": "computer", "input": {"coordinate": [1, 2]}},
        ])
        self.assertEqual([r["tool_use_id"] for r in out], ["t1"])
        self.assertNotIn("is_error", out[0])
        self.assertEqual(desktop_calls()[-1][2]["actions"],
                         [{"type": "click", "button": "left", "count": 1, "x": 1, "y": 2}])

    def test_anthropic_keeps_each_call_within_the_limits(self):
        import sistemo.desktop as d
        slept = []
        real = d.time.sleep
        d.time.sleep = slept.append
        self.addCleanup(setattr, d.time, "sleep", real)
        cu = lambda i, name, **inp: {"type": "tool_use", "id": i, "name": name, "toolset_name": "computer", "input": inp}
        out = self.sb.desktop.anthropic(
            [cu("w0", "type", text="é" * 6000)]                       # 12,000 bytes: two type actions
            + [cu(f"m{i}", "mouse_move", coordinate=[i, i]) for i in range(49)]  # 51 actions: a second call
            + [cu("w1", "wait", duration=30)]                         # waited here, never sent
            + [cu("e", "type", text="")]                              # nothing to type: OK, nothing sent
            + [cu("h", "hold_key", text="shift", duration=60)])       # over the desktop's limit
        calls = desktop_calls()
        self.assertEqual([len(c[2]["actions"]) for c in calls], [50, 1])
        self.assertEqual([len(a["text"].encode()) for a in calls[0][2]["actions"][:2]], [10000, 2000])
        self.assertEqual(slept, [30.0])
        self.assertNotIn("wait", [a["type"] for c in calls for a in c[2]["actions"]])
        self.assertEqual([r.get("is_error", False) for r in out], [False] * 52 + [True])
        self.assertIn("10 seconds", out[-1]["content"][0]["text"])

    def test_anthropic_single_computer_tool(self):
        out = self.sb.desktop.anthropic([
            {"id": "x", "name": "computer", "input": {"action": "scroll", "coordinate": [3, 4],
                                                       "scroll_direction": "up", "scroll_amount": 2}},
            {"id": "y", "name": "computer", "input": {"action": "zoom", "region": [0, 0, 100, 50]}},
        ])
        call = desktop_calls()[-1][2]
        self.assertEqual(call["actions"], [{"type": "scroll", "x": 3, "y": 4, "dy": -2}])
        self.assertEqual(call["region"], [0, 0, 100, 50])
        self.assertNotIn("toolset_name", out[0])
        self.assertEqual(out[1]["content"][0]["type"], "image")

    # ── OpenAI ─────────────────────────────────────────────────────────
    def test_openai_call(self):
        out = self.sb.desktop.openai({"type": "computer_call", "call_id": "c1", "actions": [
            {"type": "click", "button": "left", "x": 10, "y": 20, "keys": ["CTRL"]},
            {"type": "keypress", "keys": ["CTRL", "A"]},
            {"type": "scroll", "x": 5, "y": 5, "scroll_x": 0, "scroll_y": -250},
            {"type": "type", "text": "hi"},
            {"type": "screenshot"},
        ]})
        self.assertEqual(desktop_calls()[-1][2]["actions"], [
            {"type": "click", "button": "left", "x": 10, "y": 20, "modifiers": ["ctrl"]},
            {"type": "key", "keys": "ctrl+a"},
            {"type": "scroll", "x": 5, "y": 5, "dy": -2},
            {"type": "type", "text": "hi"},
        ])
        self.assertEqual(out["type"], "computer_call_output")
        self.assertEqual(out["call_id"], "c1")
        self.assertEqual(out["output"], {"type": "computer_screenshot", "detail": "original",
                                         "image_url": "data:image/png;base64," + base64.b64encode(PNG).decode()})

    # ── the first action waits for a desktop that is still starting ─────
    def test_first_action_waits_for_the_desktop(self):
        sb = Sandbox.connect("m1", client=self.c)
        ST.starting = 3  # three status answers say "not running yet"
        sb.desktop.click(1, 2)
        calls = desktop_calls()
        self.assertEqual([c[0] for c in calls], ["GET"] * 4 + ["POST"], calls)
        # Seen running once: a later 409 is someone stopping it, raised at once.
        ST.status = (409, {"code": "desktop_not_running", "detail": "stopped"})
        n = len(desktop_calls())
        with self.assertRaises(DesktopNotRunningError):
            sb.desktop.click(1, 2)
        self.assertEqual(len(desktop_calls()) - n, 1, "it waited again")

    def test_the_wait_gives_up_and_the_action_reports(self):
        sb = Sandbox.connect("m1", client=self.c)
        sb.desktop.READY_TIMEOUT = 0.3
        ST.status = (409, {"code": "desktop_not_running", "detail": "stopped"})
        with self.assertRaises(DesktopNotRunningError):
            sb.desktop.click(1, 2)

    # ── a person ───────────────────────────────────────────────────────
    def test_links_for_a_person(self):
        link = self.sb.desktop.watch()
        self.assertEqual(desktop_calls()[-1], ("POST", "/v1/machines/m1/desktop/links", {"mode": "view", "expires_in": 3600}))
        self.assertEqual((link.port, link.url), (6080, "https://6080-abcdefghijklmnop.sistemo.run/#sp=tok"))
        self.assertEqual(link.purpose, "desktop_view")
        self.assertNotIn("tok", repr(link))
        link = self.sb.desktop.allow_control(expires_in=600)
        self.assertEqual(desktop_calls()[-1][2], {"mode": "control", "expires_in": 600})
        self.assertEqual(link.port, 6081)
        self.sb.desktop.end_control()
        self.assertEqual(desktop_calls()[-1][:2], ("DELETE", "/v1/machines/m1/desktop/control"))
        n = len(desktop_calls())
        for bad in (59, 3601, True, "900"):
            with self.assertRaises(InvalidArgumentError):
                self.sb.desktop.allow_control(expires_in=bad)
        with self.assertRaises(InvalidArgumentError):
            self.sb.desktop.watch(expires_in=86401)
        self.assertEqual(len(desktop_calls()), n, "a refused lifetime was sent")

    def test_links_are_not_made_twice(self):
        ST.status = (503, {"code": "unavailable", "detail": "could not confirm that control started"})
        with self.assertRaises(APIError):
            self.sb.desktop.allow_control()
        self.assertEqual(len(desktop_calls()), 1)

    def test_taken_over(self):
        ST.status = (429, {"code": "desktop_taken_over", "detail": "a person has control"})
        c = Client(api_key="k", base_url=f"http://127.0.0.1:{self.srv.server_port}", rate_limit_wait=0, timeout=10)
        self.addCleanup(c.close)
        sb = Sandbox.connect("m1", client=c)
        sb.desktop._ready = True
        with self.assertRaises(DesktopTakenOverError) as e:
            sb.desktop.click(1, 1)
        self.assertIsInstance(e.exception, RateLimitError)  # what 0.5 raised
        # Not on this account: an error that says so, never "update the agent".
        ST.status = (501, {"code": "not_implemented", "detail": "taking control is not available on this account yet"})
        with self.assertRaisesRegex(NoDesktopError, "not available on this account"):
            sb.desktop.allow_control()

    def test_status_says_who_has_control(self):
        self.assertIsNone(self.sb.desktop.status().control)
        ST.control = {"active": True, "until": "2026-12-19T14:32:00Z"}
        c = self.sb.desktop.status().control
        self.assertTrue(c.active)
        self.assertEqual((c.until.hour, c.until.minute), (14, 32))
        ST.control = {"active": False, "until": None}
        self.assertEqual((self.sb.desktop.status().control.active, self.sb.desktop.status().control.until), (False, None))

    def test_rate_limit_wait_on_the_sandbox(self):
        kw = {"api_key": "k", "base_url": f"http://127.0.0.1:{self.srv.server_port}"}
        for wait, want in ((None, 120.0), (3, 3), (0, 0)):
            for sb in (Sandbox(stack="desktop", rate_limit_wait=wait, **kw), Sandbox.connect("m1", rate_limit_wait=wait, **kw)):
                self.assertEqual(sb._client.rate_limit_wait, want)
                sb._client.close()
        # It reaches the call: 0 raises at once instead of after two minutes.
        ST.status = (429, {"code": "desktop_taken_over", "detail": "a person has control"})
        sb = Sandbox.connect("m1", rate_limit_wait=0, **kw)
        self.addCleanup(sb._client.close)
        sb.desktop._ready = True
        with self.assertRaises(DesktopTakenOverError):
            sb.desktop.click(1, 1)

    # ── create ─────────────────────────────────────────────────────────
    def test_desktop_sandbox_defaults_to_2_gb(self):
        for kw, want in (({"stack": "desktop"}, 2048), ({}, 1024), ({"stack": "desktop", "memory_mb": 4096}, 4096)):
            ST.__init__()
            Sandbox(client=self.c, **kw)
            create = [c for c in ST.calls if c[:2] == ("POST", "/v1/machines")][-1]
            self.assertEqual(create[2]["memory_mb"], want, kw)


if __name__ == "__main__":
    unittest.main()
