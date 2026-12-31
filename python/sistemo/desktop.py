"""The desktop of a ``desktop`` sandbox — ``sb.desktop``.

One call is one turn of an agent doing computer use: a batch of mouse and
keyboard actions, run in order, then optionally one screenshot::

    with Sandbox(stack="desktop") as sb:
        shot = sb.desktop.screenshot()
        sb.desktop.click(640, 400)
        sb.desktop.type("hello")
        r = sb.desktop.act([{"type": "key", "keys": "Return"}], screenshot="png")

For a model's computer-use tool, :meth:`Desktop.anthropic` and
:meth:`Desktop.openai` turn its calls into one batch and its tool results.
"""

from __future__ import annotations

import base64
import shlex
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Iterable, List, Optional, Sequence

from ._client import _seg
from .errors import APIError, DesktopActionError, DesktopNotRunningError, InvalidArgumentError, NoDesktopError
from .previews import Preview, _time

if TYPE_CHECKING:  # pragma: no cover
    from .sandbox import Sandbox


@dataclass(frozen=True)
class Screenshot:
    format: str  # "png" or "jpeg"
    width: int
    height: int
    data: bytes

    @property
    def base64(self) -> str:
        return base64.b64encode(self.data).decode()

    def save(self, path: str) -> None:
        with open(path, "wb") as f:
            f.write(self.data)

    def __repr__(self) -> str:
        return f"Screenshot(format={self.format!r}, width={self.width}, height={self.height}, bytes={len(self.data)})"


@dataclass(frozen=True)
class ActionError:
    action: int  # 0-based index of the action that failed
    message: str


@dataclass(frozen=True)
class DesktopControl:
    """Whether a person has the mouse and keyboard, and until when at most."""

    active: bool
    until: Optional[datetime] = None


@dataclass(frozen=True)
class DesktopResult:
    """The answer to one call. ``error`` is None when every action ran;
    otherwise it names the action that failed, and none after it ran."""

    running: bool
    width: int
    height: int
    cursor: tuple
    executed: int
    error: Optional[ActionError]
    screenshot: Optional[Screenshot]
    # None when nobody can take control of this desktop.
    control: Optional[DesktopControl] = None

    @classmethod
    def _from(cls, d: dict) -> "DesktopResult":
        cur = d.get("cursor") or {}
        err = d.get("error")
        shot = d.get("screenshot")
        ctl = d.get("control")
        return cls(
            running=bool(d.get("running")),
            width=int(d.get("width") or 0),
            height=int(d.get("height") or 0),
            cursor=(int(cur.get("x") or 0), int(cur.get("y") or 0)),
            executed=int(d.get("executed") or 0),
            error=ActionError(int(err.get("action") or 0), str(err.get("message") or "")) if err else None,
            screenshot=Screenshot(
                format=str(shot.get("format") or ""),
                width=int(shot.get("width") or 0),
                height=int(shot.get("height") or 0),
                data=base64.b64decode(shot.get("data") or ""),
            ) if shot else None,
            control=DesktopControl(bool(ctl.get("active")), _time(ctl.get("until"))) if ctl else None,
        )


# OpenAI and Anthropic key names → X key names the machine understands.
_KEY_NAMES = {
    "enter": "Return", "return": "Return", "esc": "Escape", "escape": "Escape",
    "backspace": "BackSpace", "tab": "Tab", "space": "space", "delete": "Delete", "del": "Delete",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "arrowup": "Up", "arrowdown": "Down", "arrowleft": "Left", "arrowright": "Right",
    "home": "Home", "end": "End", "pageup": "Page_Up", "pagedown": "Page_Down",
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "alt", "shift": "shift",
    "cmd": "super", "command": "super", "meta": "super", "super": "super", "win": "super",
}


def _key(name: str) -> str:
    return _KEY_NAMES.get(name.lower(), name)


def _keys(combo: str) -> str:
    """"ctrl+Enter" / "CTRL+A" → "ctrl+Return" / "ctrl+a"."""
    parts = combo.split("+")
    out = [_key(p) for p in parts]
    # A single letter keeps its case only on its own ("A" types A); in a combo
    # a modifier does the shifting.
    if len(out) > 1:
        out = [p.lower() if len(p) == 1 else p for p in out]
    return "+".join(out)


def _mods(text: Optional[str]) -> List[str]:
    return [_key(m) for m in text.split("+")] if text else []


class Desktop:
    """The desktop of one sandbox."""

    # How long the first action waits for a desktop that is still starting.
    # Measured: it is up ~1.5 s after the machine is running.
    READY_TIMEOUT = 30.0

    def __init__(self, sandbox: "Sandbox"):
        self._sb = sandbox
        self._ready = False

    def _wait_ready(self) -> None:
        """Before the first action: wait for the desktop to come up.

        A new desktop machine is running a moment before its desktop is, so the
        first action would otherwise be refused with ``desktop_not_running``.
        Waits once per Desktop; after the desktop has been seen running, a
        ``DesktopNotRunningError`` means someone stopped it, and is raised at once.
        """
        if self._ready:
            return
        deadline = time.monotonic() + self.READY_TIMEOUT
        while True:
            try:
                if self.status().running:
                    break
            except NoDesktopError:
                raise  # no desktop to wait for; open() would otherwise "succeed"
            except APIError:
                break  # any other answer: the action reports it
            if time.monotonic() >= deadline:
                break  # let the action itself report it
            time.sleep(0.25)
        self._ready = True

    # ── the one call ───────────────────────────────────────────────────
    def act(self, actions: Sequence[dict], *, screenshot: Optional[str] = None,
            region: Optional[Sequence[int]] = None) -> DesktopResult:
        """Run ``actions`` in order, then take one screenshot if ``screenshot`` is
        ``"png"`` or ``"jpeg"`` (``region`` = ``[x0, y0, x1, y1]`` for part of the
        screen). Each action is a dict with a ``type``: ``click``, ``move``,
        ``drag``, ``mouse_down``, ``mouse_up``, ``scroll``, ``type``, ``key``,
        ``hold_key`` or ``wait`` — see the docs for their fields.

        An action that fails does NOT raise: the result's ``error`` names it and
        nothing after it ran. ⚠ Never retried automatically: a repeated click is a
        second click. If the call itself fails without an answer, take a
        screenshot before repeating it.
        """
        if isinstance(actions, dict):
            raise InvalidArgumentError("actions must be a list of actions, not one action")
        self._wait_ready()
        body: dict = {"actions": list(actions)}
        if screenshot:
            body["screenshot"] = screenshot
        if region is not None:
            body["region"] = list(region)
        try:
            rec = self._sb._client.request(
                "POST", f"/v1/machines/{_seg(self._sb.id)}/desktop/actions", body, max_retries=0)
        except APIError as e:
            raise _no_desktop(e) from None
        return DesktopResult._from(rec)

    def status(self) -> DesktopResult:
        """Whether the desktop runs, its size and the pointer.

        ``running`` is False while a new machine's desktop is still starting (a few
        seconds) and when the desktop was stopped. The other calls wait for a
        starting desktop by themselves.
        """
        try:
            rec = self._sb._client.request("GET", f"/v1/machines/{_seg(self._sb.id)}/desktop")
        except DesktopNotRunningError:
            return DesktopResult(False, 0, 0, (0, 0), 0, None, None)
        except APIError as e:
            raise _no_desktop(e) from None
        return DesktopResult._from(rec)

    # ── a person ───────────────────────────────────────────────────────
    def watch(self, expires_in: int = 3600) -> Preview:
        """A private link for a person to see the screen: open ``link.url`` in a
        browser. View only: the machine ignores the mouse and keyboard of it.

        ⚠ Whoever has the link sees everything on the screen.
        """
        return self._link("view", expires_in, 86400)

    def allow_control(self, expires_in: int = 900) -> Preview:
        """Let a person use the mouse and keyboard, through the private link this
        returns, for at most ``expires_in`` seconds (an hour at most).

        Your own actions pause at once: they wait for the hand-back
        (``rate_limit_wait``, 120 s by default), then raise
        :class:`DesktopTakenOverError`. Screenshots still work, and show what the
        person does. It ends when you call :meth:`end_control`, when the time is
        up, when nobody opens the link for 10 minutes, or 2 minutes after the
        person disconnects.
        """
        return self._link("control", expires_in, 3600)

    def end_control(self) -> None:
        """Take the desktop back. The control links stop working. Succeeds when
        nobody has control."""
        try:
            self._sb._client.request("DELETE", f"/v1/machines/{_seg(self._sb.id)}/desktop/control")
        except APIError as e:
            raise _no_desktop(e) from None

    def _link(self, mode: str, expires_in: int, most: int) -> Preview:
        if isinstance(expires_in, bool) or not isinstance(expires_in, int) or not 60 <= expires_in <= most:
            raise InvalidArgumentError(f"expires_in must be 60 to {most} seconds, got {expires_in!r}")
        self._wait_ready()
        try:
            # ⚠ Not retried, as for sb.preview(): a second link would be one nobody
            # holds the token of.
            rec = self._sb._client.request("POST", f"/v1/machines/{_seg(self._sb.id)}/desktop/links",
                                           {"mode": mode, "expires_in": expires_in}, max_retries=0)
        except APIError as e:
            raise _no_desktop(e) from None
        return Preview._from(rec)

    # ── helpers: one call each, raising if the action fails ─────────────
    def _one(self, action: dict) -> DesktopResult:
        r = self.act([action])
        if r.error:
            raise DesktopActionError(r)
        return r

    def screenshot(self, format: str = "png", *, region: Optional[Sequence[int]] = None) -> Screenshot:
        """The screen (or ``region`` of it) as PNG or JPEG."""
        r = self.act([], screenshot=format, region=region)
        if r.screenshot is None:
            raise DesktopActionError(r)
        return r.screenshot

    def click(self, x: Optional[int] = None, y: Optional[int] = None, *, button: str = "left",
              count: int = 1, modifiers: Optional[List[str]] = None) -> DesktopResult:
        """Click at (x, y), or where the pointer is."""
        a: dict = {"type": "click", "button": button, "count": count}
        if x is not None or y is not None:
            a["x"], a["y"] = x, y
        if modifiers:
            a["modifiers"] = modifiers
        return self._one(a)

    def double_click(self, x: Optional[int] = None, y: Optional[int] = None) -> DesktopResult:
        return self.click(x, y, count=2)

    def right_click(self, x: Optional[int] = None, y: Optional[int] = None) -> DesktopResult:
        return self.click(x, y, button="right")

    def move(self, x: int, y: int) -> DesktopResult:
        return self._one({"type": "move", "x": x, "y": y})

    def drag(self, path: Sequence[Sequence[int]]) -> DesktopResult:
        """Press at the first point, move through the rest, release."""
        return self._one({"type": "drag", "path": [list(p) for p in path]})

    def scroll(self, dy: int = 3, dx: int = 0, *, x: Optional[int] = None, y: Optional[int] = None) -> DesktopResult:
        """Scroll by wheel clicks: ``dy`` > 0 is down."""
        a: dict = {"type": "scroll"}
        if dy:
            a["dy"] = dy
        if dx:
            a["dx"] = dx
        if x is not None or y is not None:
            a["x"], a["y"] = x, y
        return self._one(a)

    def type(self, text: str) -> DesktopResult:
        """Type ``text`` exactly as written."""
        return self._one({"type": "type", "text": text})

    def key(self, keys: str, repeat: int = 1) -> DesktopResult:
        """Press a key or a combination: ``"Return"``, ``"ctrl+l"``."""
        return self._one({"type": "key", "keys": _keys(keys), "repeat": repeat})

    def wait(self, seconds: float) -> DesktopResult:
        return self._one({"type": "wait", "duration_ms": max(1, int(seconds * 1000))})

    def open(self, url: str, *, new_tab: bool = True) -> None:
        """Open ``url`` in the desktop's browser, in a new tab.

        ``new_tab=False`` loads it in the tab on screen instead: every tab keeps its
        memory, so a long run on a small machine should reuse one. It starts the
        browser if none is open.
        """
        if not isinstance(url, str) or not url or "\n" in url:
            raise InvalidArgumentError("url must be a non-empty single-line string")
        self._wait_ready()
        bar = self._address_bar() if not new_tab else None
        if bar:
            # Delete drops what the address bar completed from its history;
            # without it "/a" opened "/a/long/path".
            r = self.act([{"type": "click", "x": bar[0], "y": bar[1]}, {"type": "key", "keys": "ctrl+a"},
                          {"type": "type", "text": url},
                          {"type": "key", "keys": "Delete"}, {"type": "key", "keys": "Return"}])
            if r.error:
                raise DesktopActionError(r)
            return
        ran = self._sb.run(_open_script(url))
        if ran.exit_code != 0:
            why = ran.stderr.strip() or f"exit code {ran.exit_code}"
            raise DesktopActionError(DesktopResult(True, 0, 0, (0, 0), 0, ActionError(0, why), None),
                                     f"the browser did not start: {why}")

    def _address_bar(self) -> "Optional[tuple]":
        r = self._sb.run(_ADDRESS_BAR_SCRIPT)
        parts = r.stdout.split() if r.exit_code == 0 else []
        return (int(parts[0]), int(parts[1])) if len(parts) == 2 else None

    # ── adapters for computer-use tools ─────────────────────────────────
    def anthropic(self, tool_uses: Iterable[Any]) -> List[dict]:
        """Run Claude's computer-use calls from one turn; return their tool results.

        ``tool_uses`` are the turn's ``tool_use`` blocks (objects or dicts) of the
        ``computer_toolset_20260801`` toolset (name = the member, e.g.
        ``left_click``) or of the single ``computer`` tool (``input.action``).
        Other tools' blocks are skipped — answer those yourself. They run in
        order, in as few calls as screenshots allow; after a failure every later
        block answers "Not executed", as the toolset requires. Each result
        carries ``toolset_name: "computer"`` for toolset blocks.
        """
        blocks = [b for b in (_block(t) for t in tool_uses) if b["kind"]]
        answers: dict = {}  # tool_use_id -> tool_result, returned in block order
        pending: List[dict] = []
        actions: List[dict] = []
        failed = False

        def flush(shot_block: Optional[dict]) -> None:
            nonlocal failed, pending, actions
            if not actions and not shot_block and all(b["name"] != "cursor_position" for b in pending):
                for b in pending:  # nothing to send: e.g. an empty `type`
                    answers[b["id"]] = _tool_result(b, text="OK")
                pending = []
                return
            region = shot_block["region"] if shot_block else None
            r = self.act(actions, screenshot="png" if shot_block else None, region=region)
            done = 0
            for b in pending:
                n = len(b["actions"])
                if r.error and done + n > r.executed:
                    answers[b["id"]] = _tool_result(b, error=r.error.message)
                    failed = True
                    break
                answers[b["id"]] = _tool_result(b, text=_text_for(b, r))
                done += n
            if not failed and shot_block:
                if r.screenshot is None:  # it used to answer "OK", with no picture
                    answers[shot_block["id"]] = _tool_result(
                        shot_block, error=r.error.message if r.error else "no screenshot was returned")
                    failed = True
                else:
                    answers[shot_block["id"]] = _tool_result(shot_block, image=r.screenshot)
            pending, actions = [], []

        for b in blocks:
            if failed:
                break
            if b["kind"] == "error":
                if pending:  # the blocks before it still run
                    flush(None)
                if not failed:
                    answers[b["id"]] = _tool_result(b, error=b["message"])
                    failed = True
            elif b["kind"] == "shot":
                flush(b)
            elif b["kind"] == "sleep":
                # Waiting needs nothing from the screen: run what came before,
                # then wait here, so a long wait never counts against a call.
                if pending:
                    flush(None)
                if not failed:
                    time.sleep(b["seconds"])
                    answers[b["id"]] = _tool_result(b, text="OK")
            else:
                if pending and len(actions) + len(b["actions"]) > _MAX_ACTIONS:
                    flush(None)
                    if failed:
                        break
                pending.append(b)
                actions.extend(b["actions"])
        if pending and not failed:
            flush(None)
        # Every block gets an answer; after a failure, the rest did not run.
        return [answers.get(b["id"]) or _tool_result(b, error="Not executed: an earlier computer action in this turn failed.")
                for b in blocks]

    def openai(self, computer_call: Any) -> dict:
        """Run an OpenAI ``computer_call`` (its ``actions`` list) and return the
        ``computer_call_output`` with the screenshot taken after them.

        ⚠ Pending safety checks are yours to handle before calling this.
        """
        call = computer_call if isinstance(computer_call, dict) else _as_dict(computer_call)
        acts = call.get("actions") or ([call["action"]] if call.get("action") else [])
        batch = [a for a in (_openai_action(_as_dict(x)) for x in acts) if a]
        r = self.act(batch, screenshot="png")
        if r.error:
            raise DesktopActionError(r)
        return {
            "type": "computer_call_output",
            "call_id": call.get("call_id"),
            "output": {"type": "computer_screenshot", "image_url": "data:image/png;base64," + r.screenshot.base64,
                       "detail": "original"},
        }


# Brings a browser window to the front and prints the middle of its address bar
# ("x y" on the screen); exit 1 when no window has one.
#
# ⚠ open() CLICKS the address bar; it does not press ctrl+l. Chromium offers a
# shortcut to the page first, so text typed right after ctrl+l went into the page
# until the page had declined it: the start of the URL was lost, and the rest was
# sent to a search engine. Measured on a real machine against a page that keeps
# its thread busy: ctrl+l 3 of 20 right, ctrl+l and a 0.3 s wait 4 of 20, a click
# 20 of 20. A click on the browser's own controls never passes through the page.
#
# 62 is the address bar's centre below the window's top. Pop-ups (role "pop-up")
# and full-screen windows have no such bar, and a click there would land in the
# page: they are skipped, and open() then uses a new tab.
_ADDRESS_BAR_SCRIPT = r"""for id in $(desktop-run xdotool search --onlyvisible --class chromium 2>/dev/null | tac); do
  p=$(desktop-run xprop -id "$id" WM_WINDOW_ROLE _NET_WM_STATE 2>/dev/null)
  case "$p" in
    *FULLSCREEN*) continue ;;
    *'"browser"'*) ;;
    *) continue ;;
  esac
  desktop-run xdotool windowactivate --sync "$id" || exit 1
  desktop-run xwininfo -id "$id" | awk '/Absolute upper-left X/{x=$NF} /Absolute upper-left Y/{y=$NF} /Width:/{w=$NF}
    END{if (w == "") exit 1; print x + int(w / 2), y + 62}'
  exit
done
exit 1
"""

# Starts the browser in the background and watches it for a second: a browser
# that cannot start exits within that time, and its exit status and last output
# are the answer. One that is still running has started; one that exits 0 handed
# the URL to the browser already open. (Until 0.5.1 the browser was only
# backgrounded, so a failed start reported success.) A finished child stays a
# zombie until waited on, so "gone" is read from /proc, not `kill -0`.
_OPEN_SCRIPT = """log=$(mktemp)
setsid chromium-desktop {url} >"$log" 2>&1 </dev/null &
pid=$!
i=0
while [ $i -lt 10 ]; do
  st=$(cut -d' ' -f3 /proc/$pid/stat 2>/dev/null)
  if [ -z "$st" ] || [ "$st" = Z ]; then
    wait $pid; rc=$?
    [ $rc -eq 0 ] || tail -c 1000 "$log" >&2
    rm -f "$log"; exit $rc
  fi
  sleep 0.1; i=$((i+1))
done
rm -f "$log"
"""


def _open_script(url: str) -> str:
    return _OPEN_SCRIPT.format(url=shlex.quote(url))


def _no_desktop(e: APIError) -> APIError:
    if e.status == 501:
        return NoDesktopError(e.status, e.detail, e.code, e.body, retry_after=e.retry_after, request_id=e.request_id)
    return e


def _as_dict(o: Any) -> dict:
    if isinstance(o, dict):
        return o
    if hasattr(o, "model_dump"):
        return o.model_dump()
    return {k: getattr(o, k) for k in dir(o) if not k.startswith("_") and not callable(getattr(o, k))}


def _xy(c: Any) -> dict:
    return {"x": int(c[0]), "y": int(c[1])} if c else {}


_MAX_ACTIONS = 50       # per call (the API's limit)
_MAX_TEXT_BYTES = 10000  # per type action
_MAX_WAIT_MS = 10000     # per wait or hold_key


def _chunks(text: str) -> List[str]:
    """Split text into pieces of at most _MAX_TEXT_BYTES UTF-8 bytes, never inside a character."""
    out, cur, size = [], [], 0
    for ch in text:
        n = len(ch.encode("utf-8"))
        if size + n > _MAX_TEXT_BYTES:
            out.append("".join(cur))
            cur, size = [], 0
        cur.append(ch)
        size += n
    if cur:
        out.append("".join(cur))
    return out


_SCROLL = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}


def _block(raw: Any) -> dict:
    """One Anthropic tool_use block → what to run, or kind "" to skip it."""
    b = _as_dict(raw)
    name = b.get("name") or ""
    inp = dict(b.get("input") or {})
    # Only computer calls: a toolset member carries toolset_name "computer"; the
    # single tool is named "computer". Text, thinking and your own tools' blocks
    # are skipped.
    if b.get("type", "tool_use") != "tool_use":
        return {"kind": ""}
    toolset = b.get("toolset_name") == "computer"
    if not toolset and name != "computer":
        return {"kind": ""}
    if not toolset:
        name = inp.pop("action", "")
    out = {"id": b.get("id"), "name": name, "toolset": toolset, "actions": [], "region": None, "kind": "act"}
    mods = _mods(inp.get("text")) if name.endswith("click") or name in ("scroll", "left_click_drag") else []
    m = {"modifiers": mods} if mods else {}
    clicks = {"left_click": ("left", 1), "right_click": ("right", 1), "middle_click": ("middle", 1),
              "double_click": ("left", 2), "triple_click": ("left", 3)}
    if name == "screenshot":
        out["kind"] = "shot"
    elif name == "zoom":
        out["kind"], out["region"] = "shot", [int(v) for v in inp.get("region") or []]
    elif name in clicks:
        btn, n = clicks[name]
        out["actions"] = [{"type": "click", "button": btn, "count": n, **_xy(inp.get("coordinate")), **m}]
    elif name == "left_click_drag":
        out["actions"] = [{"type": "drag", "path": [list(inp.get("start_coordinate") or []), list(inp.get("coordinate") or [])], **m}]
    elif name == "mouse_move":
        out["actions"] = [{"type": "move", **_xy(inp.get("coordinate"))}]
    elif name in ("left_mouse_down", "left_mouse_up"):
        out["actions"] = [{"type": "mouse_down" if name.endswith("down") else "mouse_up", "button": "left"}]
    elif name == "scroll":
        dx, dy = _SCROLL.get(str(inp.get("scroll_direction") or "down"), (0, 1))
        n = int(inp.get("scroll_amount") or 3)
        a = {"type": "scroll", **_xy(inp.get("coordinate")), **m}
        if dx:
            a["dx"] = dx * n
        if dy:
            a["dy"] = dy * n
        out["actions"] = [a]
    elif name == "type":
        out["actions"] = [{"type": "type", "text": t} for t in _chunks(str(inp.get("text") or ""))]
        if len(out["actions"]) > _MAX_ACTIONS:
            out["kind"], out["actions"] = "error", []
            out["message"] = f"text over {_MAX_ACTIONS * _MAX_TEXT_BYTES} bytes is too long to type at once"
    elif name == "key":
        a = {"type": "key", "keys": _keys(str(inp.get("text") or ""))}
        if inp.get("repeat"):
            a["repeat"] = int(inp["repeat"])
        out["actions"] = [a]
    elif name == "hold_key":
        ms = max(1, int(float(inp.get("duration") or 1) * 1000))
        if ms > _MAX_WAIT_MS:
            out["kind"], out["message"] = "error", f"hold_key is limited to {_MAX_WAIT_MS // 1000} seconds on this desktop"
        else:
            out["actions"] = [{"type": "hold_key", "keys": _keys(str(inp.get("text") or "")), "duration_ms": ms}]
    elif name == "wait":
        out["kind"], out["seconds"] = "sleep", min(300.0, max(0.0, float(inp.get("duration") or 1)))
    elif name == "cursor_position":
        out["actions"] = []
    else:
        out["kind"], out["message"] = "error", f"unsupported computer action {name!r}"
    return out


def _text_for(b: dict, r: DesktopResult) -> str:
    if b["name"] == "cursor_position":
        return f"X={r.cursor[0]}, Y={r.cursor[1]}"
    return "OK"


def _tool_result(b: dict, *, text: Optional[str] = None, image: Optional[Screenshot] = None,
                 error: Optional[str] = None) -> dict:
    out: dict = {"type": "tool_result", "tool_use_id": b["id"]}
    if b.get("toolset"):
        out["toolset_name"] = "computer"
    if error is not None:
        out["is_error"] = True
        out["content"] = [{"type": "text", "text": error}]
    elif image is not None:
        out["content"] = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": image.base64}}]
    else:
        out["content"] = [{"type": "text", "text": text or "OK"}]
    return out


def _openai_action(a: dict) -> Optional[dict]:
    t = a.get("type")
    keys = a.get("keys") or []
    mods = [_key(k) for k in keys] if t in ("click", "double_click", "drag", "move", "scroll") else []
    m = {"modifiers": mods} if mods else {}
    xy = {"x": int(a["x"]), "y": int(a["y"])} if a.get("x") is not None and a.get("y") is not None else {}
    btn = {"wheel": "middle", "left": "left", "right": "right"}.get(str(a.get("button") or "left"), "left")
    if t == "click":
        return {"type": "click", "button": btn, **xy, **m}
    if t == "double_click":
        return {"type": "click", "count": 2, **xy, **m}
    if t == "move":
        return {"type": "move", **xy}
    if t == "drag":
        pts = [[int(p["x"]), int(p["y"])] if isinstance(p, dict) else [int(p[0]), int(p[1])] for p in a.get("path") or []]
        return {"type": "drag", "path": pts, **m}
    if t == "scroll":
        # OpenAI scrolls in pixels; the desktop scrolls in wheel clicks (~100 px).
        def clicks(px: Any) -> int:
            v = int(px or 0)
            return 0 if v == 0 else (max(1, abs(v) // 100) * (1 if v > 0 else -1))
        s = {"type": "scroll", **xy, **m}
        if clicks(a.get("scroll_y")):
            s["dy"] = clicks(a.get("scroll_y"))
        if clicks(a.get("scroll_x")):
            s["dx"] = clicks(a.get("scroll_x"))
        return s if ("dx" in s or "dy" in s) else None
    if t == "keypress":
        return {"type": "key", "keys": _keys("+".join(str(k) for k in keys))} if keys else None
    if t == "type":
        return {"type": "type", "text": str(a.get("text") or "")}
    if t == "wait":
        return {"type": "wait", "duration_ms": 1000}
    return None  # screenshot: taken after the batch anyway
