"""Jobs — commands that outlive the HTTP request that started them.

``sb.run(...)`` is start + wait on this handle. ``sb.start(...)`` returns it
without waiting, for stream / cancel / reconnect.
"""

from __future__ import annotations

import base64
import codecs
import time
from typing import TYPE_CHECKING, Callable, Iterator

from ._client import _seg

#: The first recheck of a running job, in seconds. Each later wait doubles, up
#: to ``poll_interval``. A command that finishes in 20 ms used to cost a full
#: second (the fixed 1 s interval); most commands end inside the first few
#: rechecks now. The doubling keeps a long job at one request per
#: ``poll_interval`` within ~1.5 s, so the steady polling rate is unchanged.
_FIRST_RECHECK = 0.1
from .errors import APIError, GoneError, MachineNotRunningError, NotFoundError, SistemoError


def _unaccountable(err: BaseException) -> bool:
    """The machine (or its job record) is gone — we cannot say what ran.

    ``start()`` still raises these. ``wait()`` / ``run()`` on a handle that
    already exists map them to ``lost``.
    """
    return isinstance(err, (MachineNotRunningError, NotFoundError, GoneError))

if TYPE_CHECKING:  # pragma: no cover
    from .sandbox import Sandbox

#: States that mean nothing further will happen.
TERMINAL = frozenset({"succeeded", "failed", "cancelled", "expired", "lost"})
#: Terminal states where we already know what the command did. An output
#: 404 after one of these is empty bytes, not a rewrite to ``lost``.
# One page of output: the most the API gives in one answer. At 64 KiB, 32 MiB of
# output took 512 requests one after another.
_OUTPUT_PAGE = 1 << 20

_KNOWN_OUTCOME = frozenset({"succeeded", "failed", "cancelled", "expired"})


class JobTimeout(SistemoError):
    """``wait()``/``stream()`` gave up waiting.

    ⚠ The job is **still running** — this is your client's patience running out,
    not the command's. The handle stays valid; poll it again later.
    """


class Job:
    """A handle on a command running inside a sandbox.

    The handle outlives the process that created it, so a crashed client can
    reconnect with ``sb.job(exec_id)`` or list what is running with
    ``sb.jobs()``.
    """

    def __init__(self, sandbox: "Sandbox", record: dict):
        self._sb = sandbox
        self.request_id: str | None = getattr(sandbox._client, "last_request_id", None)
        self._apply(record)

    # ── state ───────────────────────────────────────────────────────

    def _apply(self, rec: dict) -> "Job":
        self.id: str = str(rec.get("exec_id", "") or "")
        self.machine_id: str = str(rec.get("machine_id", "") or "")
        self.state: str = str(rec.get("state", "") or "")
        # ⚠ None until known, and None FOREVER when state == "lost". Never
        # coerce this to 0 — a zero here reads as "the command succeeded".
        raw = rec.get("exit_code")
        self.exit_code: int | None = None if raw is None else int(raw)
        self.stdout_bytes: int = int(rec.get("stdout_bytes") or 0)
        self.stderr_bytes: int = int(rec.get("stderr_bytes") or 0)
        self.truncated: bool = bool(rec.get("truncated"))
        #: The machine ran out of memory and the kernel killed this command (or
        #: something it started). It usually exits 137; this says why.
        self.oom_killed: bool = bool(rec.get("oom_killed"))
        self.started_at = rec.get("started_at")
        self.finished_at = rec.get("finished_at")
        return self

    @property
    def done(self) -> bool:
        """Whether the job reached a terminal state."""
        return self.state in TERMINAL

    @property
    def ok(self) -> bool:
        """``True`` only for a command that finished and exited 0.

        ⚠ A ``lost`` job is never ``ok``, because we cannot say that it worked —
        and a property that guessed would be worse than no property.
        """
        return self.state == "succeeded" and self.exit_code == 0

    @property
    def lost(self) -> bool:
        """The machine could not account for this job.

        ⚠ Not the same as failed. ``failed`` means it ran and returned non-zero;
        ``lost`` means we can say neither that it ran nor that it did not. Do not
        retry blindly, and do not assume completion.
        """
        return self.state == "lost"

    def __repr__(self) -> str:  # pragma: no cover
        code = "null" if self.exit_code is None else self.exit_code
        return f"<Job {self.id[:8]} {self.state} exit_code={code}>"

    # ── polling ─────────────────────────────────────────────────────

    def _mark_lost(self) -> "Job":
        self.state = "lost"
        self.exit_code = None
        return self

    def refresh(self) -> "Job":
        """Re-read the job's state from the API."""
        try:
            return self._apply(
                self._sb._client.request(
                    "GET", f"/v1/machines/{_seg(self._sb.id)}/execs/{_seg(self.id)}"
                )
            )
        except APIError as e:
            if _unaccountable(e):
                return self._mark_lost()
            raise

    def wait(self, timeout: float | None = None, poll_interval: float = 1.0) -> "Job":
        """Block until the job reaches a terminal state, then return it.

        Rechecks after 0.1 s, then 0.2, 0.4, … up to ``poll_interval`` (the
        steady rate for a long job), so a fast command returns in about the
        time it took rather than a whole interval later.

        The blocking happens **client-side**: each poll is a fast request, so no
        proxy between you and the API is ever holding a long connection.

        Raises :class:`JobTimeout` if ``timeout`` elapses first — ⚠ which does
        not stop the job. Call :meth:`cancel` if that is what you meant.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        delay = min(_FIRST_RECHECK, poll_interval)
        while True:
            if self.done:
                return self
            if deadline is not None and time.monotonic() >= deadline:
                raise JobTimeout(
                    f"job {self.id} is still {self.state} after {timeout}s "
                    f"(it is still running; poll it again or cancel it)"
                )
            # Refresh BEFORE sleeping. POST /execs returns running immediately,
            # so a hello-world `sb.run("echo hi")` would otherwise wait a full
            # poll interval for a command that finished in milliseconds.
            self.refresh()
            if self.done:
                return self
            if deadline is None:
                time.sleep(delay)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise JobTimeout(
                        f"job {self.id} is still {self.state} after {timeout}s "
                        f"(it is still running; poll it again or cancel it)"
                    )
                time.sleep(min(delay, remaining))
            delay = min(delay * 2, poll_interval)

    def cancel(self) -> "Job":
        """Stop the job: SIGTERM, a short grace period, then SIGKILL.

        Cancelling a job that already finished is a no-op, so a retried cancel
        is safe.
        """
        try:
            return self._apply(
                self._sb._client.request(
                    "DELETE", f"/v1/machines/{_seg(self._sb.id)}/execs/{_seg(self.id)}"
                )
            )
        except APIError as e:
            if _unaccountable(e):
                return self._mark_lost()
            raise

    # ── output ──────────────────────────────────────────────────────

    def _page(self, stream: str, offset: int, limit: int = _OUTPUT_PAGE) -> dict | None:
        """One page of output, or None when the machine no longer has the job."""
        try:
            return self._sb._client.request(
                "GET",
                f"/v1/machines/{_seg(self._sb.id)}/execs/{_seg(self.id)}/output"
                f"?stream={stream}&offset={offset}&limit={limit}",
            )
        except APIError as e:
            if _unaccountable(e):
                if self.state not in _KNOWN_OUTCOME:
                    self._mark_lost()
                return None
            raise

    def _follow(self, callbacks: "dict[str, Callable[[str], object] | None]") -> dict[str, str]:
        """Give each stream's output to its callback as it appears, until both end.

        Returns the whole text of the streams that had one. Both are read in turn
        by this thread, so a quiet one never holds back the other.
        """
        parts: dict[str, list[str]] = {name: [] for name, call in callbacks.items() if call}
        offsets = dict.fromkeys(parts, 0)
        decoders = {name: codecs.getincrementaldecoder("utf-8")(errors="replace") for name in parts}
        delay = _FIRST_RECHECK
        while offsets:
            quiet = True
            for name in list(offsets):
                page = self._page(name, offsets[name])
                raw = base64.b64decode((page or {}).get("data") or "")
                # ⚠ An empty page ends a stream only with eof (see stream_bytes).
                ended = page is None or (not raw and bool(page.get("eof")))
                piece = decoders[name].decode(raw, final=ended)
                if piece:
                    quiet = False
                    parts[name].append(piece)
                    try:
                        callbacks[name](piece)  # type: ignore[misc]
                    except BaseException:
                        # Nobody has a handle on this command: do not leave it running.
                        try:
                            self.cancel()
                        except Exception:
                            pass  # the callback's own error is the one to see
                        raise
                if ended:
                    del offsets[name]
                else:
                    offsets[name] = int((page or {}).get("next_offset") or offsets[name])
            if offsets:
                delay = _FIRST_RECHECK if not quiet else min(delay * 2, 0.5)
                if quiet:
                    time.sleep(delay)
        return {name: "".join(p) for name, p in parts.items()}

    def stream_bytes(
        self,
        stream: str = "stdout",
        poll_interval: float = 0.5,
        timeout: float | None = None,
        limit: int = _OUTPUT_PAGE,
    ) -> Iterator[bytes]:
        """Yield raw output bytes as they are produced, until the job ends.

        ⚠ Chunks are split on BYTE boundaries and one can end mid-character.
        Use :meth:`stream` unless you actually want bytes.
        """
        offset = 0
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            page = self._page(stream, offset, limit)
            if page is None:
                return
            offset = int(page.get("next_offset") or offset)
            raw = page.get("data") or ""
            data = base64.b64decode(raw) if raw else b""
            if data:
                yield data
                # ⚠ Loop straight back without sleeping. A producer faster than
                # the poll interval would otherwise be read at one page per
                # interval, turning a 30-second build log into minutes of
                # trickle for no reason.
                continue
            # ⚠ Stop on eof, NEVER on an empty page. An empty page from a running
            # job means "nothing new yet"; treating it as the end truncates the
            # output of every job that pauses to think.
            if page.get("eof"):
                return
            if deadline is not None and time.monotonic() >= deadline:
                raise JobTimeout(f"job {self.id} produced no further output within {timeout}s")
            time.sleep(poll_interval)

    def stream(
        self,
        stream: str = "stdout",
        poll_interval: float = 0.5,
        timeout: float | None = None,
    ) -> Iterator[str]:
        """Yield output as text as it is produced.

        ⚠ Decoding is INCREMENTAL. A page can end in the middle of a multi-byte
        character, and decoding each page on its own would corrupt every
        character that straddles a boundary — which, with large pages, is
        rare enough to survive testing and common enough to corrupt real logs.
        """
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        for chunk in self.stream_bytes(stream, poll_interval, timeout):
            text = decoder.decode(chunk)
            if text:
                yield text
        # Flush whatever partial sequence is left, so a truncated final
        # character surfaces as U+FFFD rather than silently disappearing.
        tail = decoder.decode(b"", final=True)
        if tail:
            yield tail

    def output(self, stream: str = "stdout") -> bytes:
        """Read everything written to ``stream`` so far, without waiting."""
        buf = bytearray()
        offset = 0
        while True:
            page = self._page(stream, offset)
            if page is None:
                return bytes(buf)
            raw = page.get("data") or ""
            data = base64.b64decode(raw) if raw else b""
            buf.extend(data)
            nxt = int(page.get("next_offset") or offset)
            if not data or nxt <= offset:
                return bytes(buf)
            offset = nxt

    def logs(self, stream: str = "stdout") -> str:
        """:meth:`output` decoded as text."""
        return self.output(stream).decode("utf-8", errors="replace")
