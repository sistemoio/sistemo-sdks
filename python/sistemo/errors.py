"""Exception types raised by the Sistemo SDK."""

from __future__ import annotations

import builtins


class SistemoError(Exception):
    """Base class for every error raised by this SDK."""


class InvalidArgumentError(SistemoError, ValueError):
    """A value the SDK refuses before sending anything (the API would refuse it).

    It is a ``SistemoError`` like everything else this SDK raises — the JS SDK
    throws ``SistemoError`` for the same cases — and also a ``ValueError``, so
    code written against 0.2.1/0.2.2's plain ``ValueError`` keeps working.
    """


class _InvalidArgumentTypeError(InvalidArgumentError, TypeError):
    """An argument of the wrong TYPE (``allow="pypi.org"`` instead of a list).

    Catch it as :class:`InvalidArgumentError` / :class:`SistemoError` like every
    other local refusal; it is also a ``TypeError``, which is what 0.2.1–0.2.3
    raised for it, so existing ``except TypeError`` code keeps working.
    """


class APIError(SistemoError):
    """The API returned a non-2xx response."""

    def __init__(
        self,
        status: int,
        detail: str,
        code: str | None = None,
        body: dict | None = None,
        *,
        retry_after: float | None = None,
        request_id: str | None = None,
    ):
        self.status = status
        self.detail = detail
        self.code = code
        #: The parsed response body, when there was one.
        #:
        #: Some errors carry a field the caller genuinely needs — a failed
        #: ``start()`` returns the ``exec_id`` of a command that may well be
        #: running, and throwing that away would leave it unaddressable.
        self.body = body or {}
        #: Seconds from ``Retry-After``, as the API sent it (0.4.1: it was capped
        #: at 60, so an hour read as a minute). The SDK itself never sleeps more
        #: than 60 s on one retry. ``None`` when the header was absent or unparseable.
        self.retry_after = retry_after
        self._request_id = request_id
        #: Whether sending the identical request again later can succeed without
        #: changing anything (from the API; ``None`` when the API did not say).
        raw_retry = self.body.get("retryable")
        self.retryable: bool | None = None if raw_retry is None else bool(raw_retry)
        #: The docs entry for :attr:`code` — what it means and what to do.
        doc = self.body.get("doc_url")
        self.doc_url: str | None = str(doc) if doc else None
        msg = f"[{status}] {detail}"
        if code:
            msg += f" ({code})"
        super().__init__(msg)

    @property
    def request_id(self) -> str | None:
        """Correlation id for this call (body, then the ``X-Request-Id`` we sent)."""
        if self._request_id:
            return self._request_id
        rid = self.body.get("request_id")
        return str(rid) if rid else None


class AuthError(APIError):
    """401/403 — the API key is missing, invalid, revoked, or lacks the scope."""


class QuotaExceededError(APIError):
    """403 `quota_exceeded` — this request would exceed an account limit.

    Deliberately NOT an :class:`AuthError`, even though both arrive as 403. The
    two need opposite handling and conflating them sends callers to the wrong
    place entirely:

    * :class:`AuthError` — the credential cannot do this. Retrying never helps;
      fix the key or its scope.
    * ``QuotaExceededError`` — the credential is fine and the request is valid.
      **Retrying succeeds once the resource is freed** (stop or destroy a
      machine, delete a volume) or the limit is raised.

    :attr:`detail` names the dimension that bound and how much of it is in use.
    ``GET /v1/quotas`` reports every limit alongside current usage.

    A message mentioning "fleet limit" is a rarer variant: a fleet-wide ceiling
    rather than your plan, which topping up will not lift.
    """


class InsufficientBalanceError(APIError):
    """402 `insufficient_balance` — the prepaid wallet cannot cover this.

    Distinct from :class:`QuotaExceededError` (free a resource and retry) and
    from :class:`AuthError` (the key is fine). Top up; freeing machines does
    not help. Anything that creates ongoing cost — a machine create or start,
    a volume, a snapshot — is refused this way.
    """


class PublicPreviewRequiresPaymentError(APIError):
    """403 `public_preview_requires_payment` — public preview links (no token
    needed) are for paid accounts. Top up once, or create a private link.

    Deliberately NOT an :class:`AuthError`: the key works, and a private link
    with the same call succeeds.
    """


class PublicPreviewUnavailableError(APIError):
    """403 `public_preview_unavailable` — public preview links are not offered
    yet. Create a private link (the default). Not an :class:`AuthError` either.
    """


class PreviewLimitError(APIError):
    """409 `preview_limit` — the sandbox has its most open preview links (20), or
    links on its most ports (5). Revoke one with ``sb.previews.revoke(...)``."""


class DesktopNotRunningError(APIError):
    """409 `desktop_not_running` — the sandbox's desktop is not running. A desktop
    sandbox starts it at boot; one stopped by hand is started again with
    ``sb.run("systemctl start sistemo-desktop")``."""


class NoDesktopError(APIError):
    """501 from a desktop call — this sandbox has no desktop (create it with
    ``Sandbox(stack="desktop")``), or its desktop cannot do this: the message says
    which."""


class DesktopActionError(SistemoError):
    """A desktop helper's action failed on the machine. ``result`` says which
    action (``result.error.action``) and how many ran before it."""

    def __init__(self, result, message=None):
        self.result = result
        err = result.error
        super().__init__(message or (f"action {err.action} failed: {err.message}" if err else "a desktop action failed"))


class NotFoundError(APIError):
    """404 — the resource does not exist (or isn't yours)."""


class GoneError(APIError):
    """410 — it existed and is no longer retained.

    Deliberately NOT a :class:`NotFoundError`. Telling a caller their job never
    existed, when in fact its record or output aged out, invites them to re-run
    work that already ran.
    """


class AsyncExecUnsupportedError(APIError):
    """501 — this machine's image predates async exec.

    **Do not retry.** The in-guest agent is baked into the image, so the answer
    cannot change until the image is rebuilt (or the agent is updated in place).
    This is deliberately distinct from a 502/503, which mean "ask again".
    """


class ExecStartUnconfirmed(APIError):
    """503 — we could not confirm the command started, and it may be running.

    **This is not a failure.** The most dangerous thing a caller can do here is
    treat it as one and start the command again.

    :attr:`exec_id` is the handle. Poll it::

        try:
            job = sb.start("./deploy.sh")
        except ExecStartUnconfirmed as e:
            job = sb.job(e.exec_id)   # find out what actually happened
            job.wait()
    """

    @property
    def exec_id(self) -> str:
        return str(self.body.get("exec_id", "") or "")


class RateLimitError(APIError):
    """429 — slow down."""


class DesktopTakenOverError(RateLimitError):
    """429 `desktop_taken_over` — a person has control of the desktop, so nothing
    ran. Raised after waiting ``rate_limit_wait`` for them to hand it back
    (120 s by default). ``sb.desktop.screenshot()`` works meanwhile."""


class DailyLimitError(RateLimitError):
    """429 `daily_limit` — the free plan's running time for today is used, so no
    machine can be created or started. ``retry_after`` is the seconds until it can
    (the next day in UTC); the message has the time. Not waited out."""


class TooManyExecsError(APIError):
    """409 `too_many_execs` — this machine already has 16 commands running.

    Wait for one to finish. Minting a new ``exec_id`` does not help; that is
    :class:`APIError` with ``exec_id_in_use``, which means "this id is taken".
    """


class ProcessLimitError(APIError):
    """409 `machine_process_limit` — the guest's process cap is full."""


class DiskFullError(APIError):
    """409 `machine_disk_full` — the guest has no space left to start this."""


class OutOfMemoryError(APIError):
    """409 `machine_out_of_memory` — the guest refused this for lack of RAM."""


class MachineNotRunningError(APIError):
    """409 `machine_not_running` — the machine is stopped or destroyed.

    Raised by ``start()``. ``wait()`` / ``run()`` on a job that was already
    started map this to ``lost`` instead: the command may have run, and we
    can no longer say.
    """


class MachineTimeout(SistemoError):
    """``Sandbox.wait()`` reached its deadline before the machine was running.

    The machine is unchanged. This is the caller's deadline, not a failure
    reported by the API.
    """


class FileNotFoundError(NotFoundError, builtins.FileNotFoundError):  # noqa: A001
    """404 ``file_not_found`` — nothing at that path in the sandbox.

    Also Python's own ``FileNotFoundError``, so a plain ``except`` catches it. A
    missing *machine* is a plain :class:`NotFoundError`.
    """


class FileExistsError(APIError, builtins.FileExistsError):  # noqa: A001
    """409 ``file_exists``. Also Python's own ``FileExistsError``."""


class IsADirectoryError(APIError, builtins.IsADirectoryError):  # noqa: A001
    """409 ``is_directory``. Also Python's own ``IsADirectoryError``."""


class NotADirectoryError(APIError, builtins.NotADirectoryError):  # noqa: A001
    """409 ``not_directory``. Also Python's own ``NotADirectoryError``."""


class FileTooLargeError(APIError):
    """413 ``file_too_large`` — a file may be at most 5 GiB."""


class PreconditionFailedError(APIError):
    """412 — ``if_absent`` or ``if_sha256`` did not hold. Nothing was changed."""


class FileIntegrityError(SistemoError):
    """The bytes do not match their SHA-256."""


class TransferError(SistemoError):
    """An upload stopped part way. Nothing at the target path has changed.

    Pass this exception as ``resume=`` to
    :meth:`~sistemo.files.Files.upload` to go on from where it stopped, within
    an hour. ``__cause__`` says why it stopped.
    """

    def __init__(self, message: str, upload_id: str = "", offset: int = 0):
        super().__init__(message)
        self.upload_id = upload_id
        self.offset = offset


class TransferCancelled(TransferError):
    """The ``cancel`` event was set during a transfer."""


class FileChangedError(SistemoError):
    """The file kept changing while it was being read."""


class FileEncodingError(SistemoError, UnicodeDecodeError):
    """``files.read(path)`` (text) on a file that is not UTF-8 — read it with ``"bytes"``.

    The JS SDK's error of the same name. It is also a ``UnicodeDecodeError`` (and
    so a ``ValueError``), so code written against 0.4.0 and earlier, which raised
    the bare ``UnicodeDecodeError``, keeps working.
    """

    def __init__(self, path: str, cause: UnicodeDecodeError):
        UnicodeDecodeError.__init__(self, cause.encoding, cause.object, cause.start, cause.end, cause.reason)
        self.path = path
        self._message = f'{path} is not UTF-8 text (byte {cause.start}); read it with format="bytes"'

    def __str__(self) -> str:
        return self._message

    def __reduce__(self):  # pickling keeps both halves
        cause = UnicodeDecodeError(self.encoding, self.object, self.start, self.end, self.reason)
        return (FileEncodingError, (self.path, cause))


#: 409 ``machine_disk_full``, under the names file code looks for.
MachineDiskFullError = DiskFullError
NotEnoughSpaceError = DiskFullError

# By `code`: these share their status with unrelated errors.
_FILE_ERRORS = {
    "file_not_found": FileNotFoundError,
    "file_exists": FileExistsError,
    "is_directory": IsADirectoryError,
    "not_directory": NotADirectoryError,
    "file_too_large": FileTooLargeError,
    "precondition_failed": PreconditionFailedError,
}


def api_error(
    status: int,
    detail: str,
    code: str | None = None,
    body: dict | None = None,
    *,
    retry_after: float | None = None,
    request_id: str | None = None,
) -> APIError:
    """Map an HTTP status to the most specific APIError subclass."""
    kw = {"retry_after": retry_after, "request_id": request_id}
    if code in _FILE_ERRORS:
        return _FILE_ERRORS[code](status, detail, code, body, **kw)
    # 403 is two different things, told apart by `code` — never by the status.
    if status == 403 and code == "quota_exceeded":
        return QuotaExceededError(status, detail, code, body, **kw)
    if status == 403 and code == "public_preview_requires_payment":
        return PublicPreviewRequiresPaymentError(status, detail, code, body, **kw)
    if status == 403 and code == "public_preview_unavailable":
        return PublicPreviewUnavailableError(status, detail, code, body, **kw)
    if status == 402:
        return InsufficientBalanceError(status, detail, code, body, **kw)
    if status in (401, 403):
        return AuthError(status, detail, code, body, **kw)
    if status == 404:
        return NotFoundError(status, detail, code, body, **kw)
    if status == 410:
        return GoneError(status, detail, code, body, **kw)
    if status == 429:
        if code == "desktop_taken_over":
            return DesktopTakenOverError(status, detail, code, body, **kw)
        if code == "daily_limit":
            return DailyLimitError(status, detail, code, body, **kw)
        return RateLimitError(status, detail, code, body, **kw)
    if status == 409:
        if code == "too_many_execs":
            return TooManyExecsError(status, detail, code, body, **kw)
        if code == "machine_process_limit":
            return ProcessLimitError(status, detail, code, body, **kw)
        if code == "machine_disk_full":
            return DiskFullError(status, detail, code, body, **kw)
        if code == "machine_out_of_memory":
            return OutOfMemoryError(status, detail, code, body, **kw)
        if code == "machine_not_running":
            return MachineNotRunningError(status, detail, code, body, **kw)
        if code == "preview_limit":
            return PreviewLimitError(status, detail, code, body, **kw)
        if code == "desktop_not_running":
            return DesktopNotRunningError(status, detail, code, body, **kw)
        # exec_id_in_use / conflict: a plain APIError — nothing started.
    if status == 501:
        return AsyncExecUnsupportedError(status, detail, code, body, **kw)
    # ⚠ Only a 503 that NAMES an exec is the unconfirmed-start case. A plain 503
    # (no host available, say) is an ordinary retryable error and must not be
    # dressed up as a command that might be running.
    if status == 503 and body and body.get("exec_id"):
        return ExecStartUnconfirmed(status, detail, code, body, **kw)
    return APIError(status, detail, code, body, **kw)
