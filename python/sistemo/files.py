"""Files inside a running sandbox — ``sb.files``."""

from __future__ import annotations

import hashlib
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterator

from ._client import Page, _seg
from .errors import (
    FileChangedError,
    FileExistsError,
    FileIntegrityError,
    FileNotFoundError,
    InvalidArgumentError,
    NotADirectoryError,
    SistemoError,
)

if TYPE_CHECKING:  # pragma: no cover
    from .sandbox import Sandbox

# One PUT. The API accepts 32 MiB; a smaller part fits a slow link inside the
# client's timeout and costs less to repeat.
_WRITE_PART = 8 << 20

# How often a read starts over when the file changes underneath it.
_READ_TRIES = 3


@dataclass(frozen=True)
class FileInfo:
    """One file, directory or link in the sandbox."""

    path: str
    name: str
    #: ``file``, ``dir``, ``symlink`` or ``other``.
    type: str
    size: int
    #: Octal text, like ``"0644"``.
    mode: str
    owner: str
    group: str
    #: RFC 3339.
    mtime: str
    symlink_target: str | None = None
    #: Set after a write.
    sha256: str | None = None
    #: Changes whenever the file does.
    version: str | None = None

    @classmethod
    def _of(cls, rec: dict) -> "FileInfo":
        try:
            return cls(
                path=rec["path"], name=rec["name"], type=rec["type"], size=int(rec["size"]),
                mode=rec["mode"], owner=rec["owner"], group=rec["group"], mtime=rec["mtime"],
                symlink_target=rec.get("symlink_target"), sha256=rec.get("sha256"),
                version=rec.get("version"),
            )
        except (KeyError, TypeError, ValueError) as e:
            raise SistemoError(f"invalid file record in the response: {e!r}") from e


class Files:
    """Read and write files in a **running** sandbox.

    ::

        sb.files.write_text("/work/in.csv", "a,b\\n1,2\\n")
        sb.run("python3 /work/job.py")
        data = sb.files.read_bytes("/work/out.parquet")

    A relative path starts at ``/root``. Every transfer is checked with SHA-256.
    On a stopped sandbox each call raises
    :class:`~sistemo.errors.MachineNotRunningError`.
    """

    def __init__(self, sandbox: "Sandbox"):
        self._sb = sandbox

    def _url(self, suffix: str, query: dict) -> str:
        pairs = [(k, "true" if v is True else str(v)) for k, v in query.items() if v is not None and v is not False]
        # ⚠ surrogatepass would send bytes that are not UTF-8; refuse them here.
        try:
            encoded = urllib.parse.urlencode(pairs)
        except UnicodeEncodeError as e:
            raise InvalidArgumentError("path must be valid text") from e
        base = f"/v1/machines/{_seg(self._sb.id)}/files" + suffix
        return base + "?" + encoded if encoded else base

    # --- write ---------------------------------------------------------------

    def write_bytes(
        self,
        path: str,
        data: bytes,
        *,
        if_absent: bool = False,
        if_sha256: str | None = None,
        mode: str | None = None,
    ) -> FileInfo:
        """Write a file. It appears complete or not at all.

        The directory must exist (see :meth:`mkdir`). ``if_absent`` refuses to
        replace anything, ``if_sha256`` replaces only a file with that hash; both
        raise :class:`~sistemo.errors.PreconditionFailedError`.
        """
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise InvalidArgumentError("data must be bytes — use write_text for a string")
        if if_sha256 == "":
            # An empty value would reach the API as "no precondition".
            raise InvalidArgumentError("if_sha256 must not be empty — omit it to write unconditionally")
        view = memoryview(data).cast("B")
        upload_id = str(uuid.uuid4())
        offset = 0
        while True:
            part = bytes(view[offset : offset + _WRITE_PART])
            final = offset + len(part) == len(view)
            # Safe to retry: the same bytes at the same offset of the same
            # upload_id are never written twice.
            out = self._sb._client.request(
                "PUT",
                self._url("/content", {
                    "path": path, "upload_id": upload_id, "offset": offset, "final": final,
                    "if_absent": if_absent, "if_sha256": if_sha256, "mode": mode,
                }),
                _raw=part,
            )
            offset += len(part)
            if final:
                break
        info = FileInfo._of(out.get("file"))
        if info.sha256 != hashlib.sha256(view).hexdigest():
            raise FileIntegrityError(f"{path}: the file written does not have the hash of the data sent")
        return info

    def write_text(self, path: str, text: str, **kwargs: Any) -> FileInfo:
        """:meth:`write_bytes` with UTF-8 text."""
        return self.write_bytes(path, text.encode("utf-8"), **kwargs)

    # --- read ----------------------------------------------------------------

    def read_bytes(self, path: str, *, expected_sha256: str | None = None) -> bytes:
        """Read a whole file into memory.

        A file that changes while it is read is read again from the start; one
        that keeps changing raises :class:`~sistemo.errors.FileChangedError`
        rather than returning a mix of two versions.
        """
        for _ in range(_READ_TRIES):
            data = self._read_once(path)
            if data is not None:
                break
        else:
            raise FileChangedError(f"{path} kept changing while it was read")
        if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256.lower():
            raise FileIntegrityError(f"{path} does not have the expected sha256")
        return data

    def _read_once(self, path: str) -> bytes | None:
        """The file, or None when it changed between two pages."""
        buf = bytearray()
        version = None
        while True:
            headers, chunk = self._sb._client.request(
                "GET", self._url("/content", {"path": path, "offset": len(buf)}), _want_raw=True
            )
            truncated = headers.get("X-File-Truncated")
            # ⚠ Without these headers it cannot be known whether the file ends here.
            if truncated not in ("true", "false") or not headers.get("X-Chunk-SHA256"):
                raise SistemoError("invalid file response: headers are missing")
            if hashlib.sha256(chunk).hexdigest() != headers["X-Chunk-SHA256"]:
                raise FileIntegrityError(f"{path}: the bytes received do not match their sha256")
            if version is not None and headers.get("X-File-Version") != version:
                return None
            version = headers.get("X-File-Version")
            buf += chunk
            if truncated == "false":
                return bytes(buf)
            if not chunk:
                raise SistemoError("invalid file response: more bytes announced but none sent")

    def read_text(self, path: str, **kwargs: Any) -> str:
        """:meth:`read_bytes` decoded as UTF-8."""
        return self.read_bytes(path, **kwargs).decode("utf-8")

    # --- look ----------------------------------------------------------------

    def stat(self, path: str) -> FileInfo:
        """Describe a path. A symbolic link is described itself, not its target."""
        return FileInfo._of(self._sb._client.request("GET", self._url("/stat", {"path": path})))

    def exists(self, path: str) -> bool:
        """Whether anything is at ``path``.

        ⚠ False only for a missing file. A missing sandbox still raises.
        """
        try:
            self.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return False
        return True

    def list(
        self, path: str, depth: int = 1, *, limit: int | None = None, cursor: str | None = None
    ) -> "Page":
        """One page (up to 1000) of a directory, in name order.

        ``next_cursor`` is ``None`` on the last page; :meth:`iter` walks them all.
        """
        out = self._sb._client.request(
            "GET", self._url("", {"path": path, "depth": depth, "limit": limit, "cursor": cursor})
        )
        return Page([FileInfo._of(e) for e in out.get("entries") or []], out.get("next_cursor") or None)

    def iter(self, path: str, depth: int = 1) -> Iterator[FileInfo]:
        """Yield every entry of a directory, following every page."""
        cursor = None
        while True:
            page = self.list(path, depth, cursor=cursor)
            yield from page
            if not page.next_cursor or page.next_cursor == cursor:
                return
            cursor = page.next_cursor

    # --- change --------------------------------------------------------------

    def mkdir(self, path: str, *, parents: bool = False, mode: str | None = None) -> FileInfo:
        """Create a directory. With ``parents``, an existing one is fine."""
        body: dict = {"path": path, "parents": parents}
        if mode is not None:
            body["mode"] = mode
        return FileInfo._of(self._sb._client.request("POST", self._url("/mkdir", {}), body))

    def remove(self, path: str, *, recursive: bool = False) -> None:
        """Remove a file, or a directory with everything in it.

        ⚠ Never retried: if the answer was lost, a second try could remove a file
        created at that path since.
        """
        self._sb._client.request("DELETE", self._url("", {"path": path, "recursive": recursive}), max_retries=0)

    def rename(self, old: str, new: str, *, overwrite: bool = False) -> FileInfo:
        """Move a file or directory. Both paths must be on the same disk."""
        return FileInfo._of(
            self._sb._client.request("POST", self._url("/rename", {}), {"from": old, "to": new, "overwrite": overwrite})
        )

    def chmod(
        self, path: str, mode: str | None = None, *, owner: str | None = None, group: str | None = None
    ) -> FileInfo:
        """Change mode (octal text), owner or group."""
        body = {"path": path, "mode": mode, "owner": owner, "group": group}
        return FileInfo._of(
            self._sb._client.request("POST", self._url("/chmod", {}), {k: v for k, v in body.items() if v is not None})
        )

    # --- names other sandbox SDKs use ----------------------------------------

    def read(self, path: str, format: str = "text") -> "str | bytes":
        """:meth:`read_text`, or :meth:`read_bytes` with ``format="bytes"``."""
        if format == "text":
            return self.read_text(path)
        if format == "bytes":
            return self.read_bytes(path)
        raise InvalidArgumentError('format must be "text" or "bytes"')

    def write(self, path: str, data: "str | bytes") -> FileInfo:
        """:meth:`write_text` or :meth:`write_bytes`, by the type of ``data``."""
        return self.write_text(path, data) if isinstance(data, str) else self.write_bytes(path, data)

    def make_dir(self, path: str) -> bool:
        """Create a directory and its parents. False if it already exists."""
        if self.exists(path):
            return False
        try:
            self.mkdir(path, parents=True)
        except FileExistsError:
            return False
        return True

    get_info = stat
