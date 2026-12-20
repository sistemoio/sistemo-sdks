"""Sending the parts of one file, over several connections where that helps."""

from __future__ import annotations

import hashlib
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from .errors import APIError, TransferCancelled

if TYPE_CHECKING:  # pragma: no cover
    from ._client import Client

#: A file with more than this left to send asks whether its parts may go at once.
PARALLEL_FROM = 4 << 20
#: Part sizes when several go at once. ⚠ Each connection starts small and grows
#: only with the speed it measured: eight large parts sharing a slow line would
#: each outlast the request timeout, where one at a time would not.
MIN_PART = 1 << 20
MAX_PART = 4 << 20
PART_SECONDS = 4.0
#: How far past the first missing byte parts are sent: what a resumed upload may
#: have to send again.
WINDOW = 64 << 20
#: How long a helper stays away after the API said "too many at once".
BACK_OFF = 5.0

# Connections beyond the caller's own, for the whole process. An account may have
# 16 transfers at once, so a program that already uploads from many threads must
# not multiply them.
_extra = threading.BoundedSemaphore(7)


class Upload:
    """One upload: sends ``total`` bytes from ``offset`` on, then the final request.

    ``put(offset, data, final, **request_options)`` sends one part and returns the
    answer. ``read(n)`` returns the next n bytes of the source, in order. ``acked``
    is where a resumed upload can go on.
    """

    def __init__(
        self, client: "Client", put: "Callable[..., dict]", read: "Callable[[int], bytes]",
        offset: int, total: int, part: int, digest: Any = None,
        on_progress: "Callable[[int, int], None] | None" = None, cancel: "threading.Event | None" = None,
        name: str = "", upload_id: str = "",
    ):
        self.client, self.put, self._read = client, put, read
        self.total, self.part = total, part
        self.digest = digest or hashlib.sha256()
        self.on_progress, self.cancel = on_progress, cancel
        self.name, self.upload_id = name, upload_id
        self.acked = offset
        self._next = offset  # the first byte nobody has taken
        self._sent = offset  # bytes answered, in any order
        self._reported = offset
        self._cond = threading.Condition()
        self._ahead: dict[int, int] = {}  # answered parts past a missing one: start -> end
        self._again: list[tuple[int, bytes]] = []  # parts a helper gave back
        self._stop = False
        self._error: BaseException | None = None  # reading the source failed

    def run(self) -> dict:
        """Returns the answer to the final request."""
        if self.total - self.acked > PARALLEL_FROM:
            self._check_cancel()
            # An empty part opens the upload, and its answer says whether the sandbox
            # takes the others in any order. One with an older agent does not.
            if self.put(self.acked, b"", False).get("parallel") is True:
                self._at_once()
                return self.put(self.total, b"", True)
        while True:
            self._check_cancel()
            n = min(self.part, self.total - self.acked)
            data = self._take(n)
            final = self.acked + n == self.total
            out = self.put(self.acked, data, final)
            self.acked += n
            self._sent = self.acked
            self._progress(always=True)
            if final:
                return out

    def _take(self, n: int) -> bytes:
        data = self._read(n)
        self.digest.update(data)
        self._next += n
        return data

    def _check_cancel(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise TransferCancelled(
                f"upload of {self.name} cancelled at {self.acked} of {self.total} bytes", self.upload_id, self.acked
            )

    def _progress(self, always: bool = False) -> None:
        """Only ever called on the caller's own thread."""
        sent = self._sent
        if self.on_progress is not None and (always or sent > self._reported):
            self._reported = sent
            self.on_progress(sent, self.total)

    # --- several at once -----------------------------------------------------

    def _at_once(self) -> None:
        helpers = []
        try:
            while len(helpers) < (self.total - self.acked - 1) // MIN_PART and _extra.acquire(blocking=False):
                t = threading.Thread(target=self._help, name="sistemo-upload", daemon=True)
                try:
                    t.start()
                except RuntimeError:  # no more threads here: go on with what there is
                    _extra.release()
                    break
                helpers.append(t)
            size = MIN_PART
            while True:
                self._check_cancel()
                self._progress()
                with self._cond:
                    if self._error is not None:
                        raise self._error
                    if self.acked == self.total:
                        break
                    item = self._pick(size)
                    if item is None:  # the helpers have the rest
                        self._cond.wait(0.5)
                        continue
                size = self._send(item)
            self._progress()
        finally:
            with self._cond:
                self._stop = True
                self._cond.notify_all()
        for t in helpers:  # nothing is under way any more, so this does not wait
            t.join(1)

    def _help(self) -> None:
        size = MIN_PART
        try:
            while True:
                with self._cond:
                    while (item := self._pick(size)) is None:
                        if self._stop or self._error is not None or self._next == self.total:
                            return
                        self._cond.wait()
                try:
                    size = self._send(item, _rate_limit_wait=0)
                except BaseException as e:
                    status = e.status if isinstance(e, APIError) else 0
                    with self._cond:
                        # The part goes back, whatever went wrong. The caller's own
                        # thread sends it, waits and retries as always, and raises if
                        # it is refused there too.
                        self._again.append(item)
                        self._cond.notify_all()
                        if status != 429:
                            return
                        self._cond.wait_for(lambda: self._stop, BACK_OFF)
        finally:
            _extra.release()
            self.client.close()  # this thread's connection

    def _pick(self, size: int) -> "tuple[int, bytes] | None":
        """The next part to send. Caller holds the lock."""
        if self._stop or self._error is not None:
            return None
        if self._again:
            return self._again.pop(self._again.index(min(self._again)))
        start = self._next
        if start == self.total or start >= self.acked + WINDOW:
            return None
        try:
            return start, self._take(min(size, self.total - start))
        except BaseException as e:
            # ⚠ The caller must see it, whichever thread got here, and nobody may read
            # on: after a failed read the source may stand at another offset.
            self._error = e
            self._cond.notify_all()
            return None

    def _send(self, item: "tuple[int, bytes]", **options: Any) -> int:
        """Send a part; returns the size this connection's next one should have."""
        start, data = item
        began = time.monotonic()
        self.put(start, data, False, **options)
        took = max(time.monotonic() - began, 0.001)
        with self._cond:
            self._sent += len(data)
            self._ahead[start] = start + len(data)
            while self.acked in self._ahead:
                self.acked = self._ahead.pop(self.acked)
            self._cond.notify_all()
        return int(max(MIN_PART, min(MAX_PART, len(data) / took * PART_SECONDS)))
