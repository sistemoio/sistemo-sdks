"""Sistemo — run AI agents and untrusted code in real isolated microVMs.

Quickstart::

    from sistemo import Sandbox

    with Sandbox() as sb:               # reads SISTEMO_API_KEY
        result = sb.run("python3 -c 'print(2 + 2)'")
        print(result.stdout, result.exit_code)

For anything longer than a couple of minutes, start it and keep the handle::

    with Sandbox() as sb:
        job = sb.start("npm ci && npm run build", timeout=3600)
        for chunk in job.stream():
            print(chunk, end="")
        print(job.wait().exit_code)
"""

from ._client import Client, Page
from ._version import __version__
# ⚠ The four file errors named like Python's built-ins are importable but NOT in
# __all__: `from sistemo import *` must not replace the built-in FileNotFoundError.
from .errors import (  # noqa: A004
    FileExistsError,
    FileNotFoundError,
    IsADirectoryError,
    NotADirectoryError,
)
from .errors import (
    APIError,
    AsyncExecUnsupportedError,
    AuthError,
    DiskFullError,
    ExecStartUnconfirmed,
    FileChangedError,
    FileEncodingError,
    FileIntegrityError,
    FileTooLargeError,
    GoneError,
    InsufficientBalanceError,
    MachineNotRunningError,
    PreviewLimitError,
    DesktopNotRunningError,
    DesktopTakenOverError,
    DailyLimitError,
    NoDesktopError,
    DesktopActionError,
    PublicPreviewRequiresPaymentError,
    PublicPreviewUnavailableError,
    MachineTimeout,
    NotFoundError,
    OutOfMemoryError,
    ProcessLimitError,
    QuotaExceededError,
    RateLimitError,
    InvalidArgumentError,
    MachineDiskFullError,
    NotEnoughSpaceError,
    PreconditionFailedError,
    SistemoError,
    TooManyExecsError,
    TransferCancelled,
    TransferError,
)
from .files import BatchResult, FileInfo, Files
from .jobs import Job, JobTimeout
from .previews import Preview, Previews
from .sandbox import ExecResult, Sandbox

__all__ = [
    "Sandbox",
    "ExecResult",
    "Files",
    "FileInfo",
    "FileChangedError",
    "FileEncodingError",
    "FileIntegrityError",
    "FileTooLargeError",
    "MachineDiskFullError",
    "NotEnoughSpaceError",
    "PreconditionFailedError",
    "BatchResult",
    "TransferError",
    "TransferCancelled",
    "Job",
    "JobTimeout",
    "Client",
    "Page",
    "SistemoError",
    "InvalidArgumentError",
    "APIError",
    "AuthError",
    "QuotaExceededError",
    "InsufficientBalanceError",
    "TooManyExecsError",
    "ProcessLimitError",
    "DiskFullError",
    "OutOfMemoryError",
    "MachineNotRunningError",
    "MachineTimeout",
    "Preview",
    "Previews",
    "PreviewLimitError",
    "DesktopNotRunningError",
    "DesktopTakenOverError",
    "NoDesktopError",
    "DesktopActionError",
    "PublicPreviewRequiresPaymentError",
    "PublicPreviewUnavailableError",
    "NotFoundError",
    "GoneError",
    "AsyncExecUnsupportedError",
    "ExecStartUnconfirmed",
    "RateLimitError",
    "DailyLimitError",
    "__version__",
]
