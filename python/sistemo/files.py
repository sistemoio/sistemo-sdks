"""Files inside a running sandbox — ``sb.files``."""

from __future__ import annotations

import base64
import gzip
import hashlib
import os
import shlex
import shutil
import tarfile
import tempfile
import urllib.parse
import uuid
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterator, Literal, overload

from ._client import Page, _seg
from .errors import (
    FileChangedError,
    FileEncodingError,
    FileExistsError,
    FileIntegrityError,
    FileNotFoundError,
    InvalidArgumentError,
    NotADirectoryError,
    SistemoError,
    TransferCancelled,
    TransferError,
)

if TYPE_CHECKING:  # pragma: no cover
    import threading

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


@dataclass(frozen=True)
class BatchResult:
    """One file's outcome in :meth:`Files.write_files` or :meth:`Files.read_files`."""

    path: str
    ok: bool
    #: False when the sandbox stopped answering before this file was tried.
    attempted: bool
    #: The API's error code, when not ``ok``.
    code: str | None = None
    detail: str | None = None
    sha256: str | None = None
    #: A read's content.
    data: bytes | None = None


# What download_dir unpacks at most: the archive comes from code nobody vouches for,
# and a few MB of gzip can hold terabytes of zeros.
_DIR_BYTES = 5 << 30
_DIR_ENTRIES = 100_000

# The API's limits for one batch.
_BATCH_OPS = 100
_BATCH_BYTES = 4 << 20


class _Changed(Exception):
    """The file changed between two pages of a read."""


class Files:
    """Read and write files in a **running** sandbox.

    ::

        sb.files.write("/work/in.csv", "a,b\\n1,2\\n")
        sb.run("python3 /work/job.py")
        data = sb.files.read("/work/out.parquet", format="bytes")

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

    def write(
        self,
        path: str,
        data: "str | bytes",
        *,
        if_absent: bool = False,
        if_sha256: str | None = None,
        mode: str | None = None,
    ) -> FileInfo:
        """Write a file: text (as UTF-8) or bytes. It appears complete or not at all.

        Missing parent directories are created. ``if_absent`` refuses to
        replace anything, ``if_sha256`` replaces only a file with that hash; both
        raise :class:`~sistemo.errors.PreconditionFailedError`.
        """
        if isinstance(data, str):
            data = data.encode("utf-8")
        elif not isinstance(data, (bytes, bytearray, memoryview)):
            raise InvalidArgumentError("data must be str or bytes")
        if if_sha256 == "":
            # An empty value would reach the API as "no precondition".
            raise InvalidArgumentError("if_sha256 must not be empty — omit it to write unconditionally")
        view = memoryview(data).cast("B")
        return self._with_parents(path, lambda: self._write(path, view, if_absent, if_sha256, mode))

    def _with_parents(self, path: str, write: "Callable[[], Any]") -> Any:
        """Run write; if the directory is missing, create it and run it once more."""
        try:
            return write()
        except FileNotFoundError:
            parent = path.rstrip("/").rpartition("/")[0]
            if not parent:
                raise
            self._mkdir(parent)
        return write()

    def _write(
        self, path: str, view: memoryview, if_absent: bool, if_sha256: "str | None", mode: "str | None"
    ) -> FileInfo:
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

    # --- read ----------------------------------------------------------------

    @overload
    def read(self, path: str, format: "Literal['text']" = ..., *, expected_sha256: "str | None" = ...) -> str: ...

    @overload
    def read(self, path: str, format: "Literal['bytes']", *, expected_sha256: "str | None" = ...) -> bytes: ...

    def read(self, path: str, format: str = "text", *, expected_sha256: "str | None" = None) -> "str | bytes":
        """Read a whole file into memory, as UTF-8 text or with ``format="bytes"``.

        Text that is not UTF-8 raises :class:`~sistemo.errors.FileEncodingError`
        (also a ``UnicodeDecodeError``); nothing is replaced.

        A file that changes while it is read is read again from the start; one
        that keeps changing raises :class:`~sistemo.errors.FileChangedError`
        rather than returning a mix of two versions.
        """
        if format not in ("text", "bytes"):
            raise InvalidArgumentError('format must be "text" or "bytes"')
        for _ in range(_READ_TRIES):
            try:
                data = b"".join(chunk for chunk, _size in self._chunks(path))
                break
            except _Changed:
                continue
        else:
            raise FileChangedError(f"{path} kept changing while it was read")
        if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256.lower():
            raise FileIntegrityError(f"{path} does not have the expected sha256")
        if format == "bytes":
            return data
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as e:
            raise FileEncodingError(path, e) from e

    def _chunks(self, path: str) -> "Iterator[tuple[bytes, int]]":
        """Yield (verified bytes, file size); raises _Changed if the file changes."""
        offset = 0
        version = None
        while True:
            headers, chunk = self._sb._client.request(
                "GET", self._url("/content", {"path": path, "offset": offset}), _want_raw=True
            )
            truncated = headers.get("X-File-Truncated")
            # ⚠ Without these headers it cannot be known whether the file ends here.
            if truncated not in ("true", "false") or not headers.get("X-Chunk-SHA256"):
                raise SistemoError("invalid file response: headers are missing")
            if hashlib.sha256(chunk).hexdigest() != headers["X-Chunk-SHA256"]:
                raise FileIntegrityError(f"{path}: the bytes received do not match their sha256")
            if version is not None and headers.get("X-File-Version") != version:
                raise _Changed
            version = headers.get("X-File-Version")
            offset += len(chunk)
            yield chunk, int(headers.get("X-File-Size") or 0)
            if truncated == "false":
                return
            if not chunk:
                raise SistemoError("invalid file response: more bytes announced but none sent")

    # --- local files, streamed -----------------------------------------------

    def upload(
        self,
        local_path: "str | os.PathLike",
        path: str,
        *,
        if_absent: bool = False,
        if_sha256: str | None = None,
        mode: str | None = None,
        on_progress: "Callable[[int, int], None] | None" = None,
        cancel: "threading.Event | None" = None,
        resume: TransferError | None = None,
    ) -> FileInfo:
        """Upload a local file of any size (up to 5 GiB) without loading it.

        ``on_progress(sent, total)`` is called after each part. When the transfer
        stops — the network, or ``cancel`` being set — it raises
        :class:`~sistemo.errors.TransferError`; pass that back as ``resume=`` to
        go on from there. Refusals (a failed condition, a full disk) raise as
        usual.
        """
        if if_sha256 == "":
            raise InvalidArgumentError("if_sha256 must not be empty — omit it to write unconditionally")
        return self._with_parents(
            path, lambda: self._upload(local_path, path, if_absent, if_sha256, mode, on_progress, cancel, resume)
        )

    def _upload(
        self, local_path: Any, path: str, if_absent: bool, if_sha256: "str | None", mode: "str | None",
        on_progress: Any, cancel: Any, resume: "TransferError | None",
    ) -> FileInfo:
        upload_id = resume.upload_id if resume else str(uuid.uuid4())
        offset = resume.offset if resume else 0
        digest = hashlib.sha256()
        with open(local_path, "rb") as f:
            total = os.fstat(f.fileno()).st_size
            if offset > total:
                raise InvalidArgumentError("the local file is now shorter than what was already sent")
            left = offset
            while left:  # the part already sent still counts in the hash
                block = f.read(min(left, 1 << 20))
                if not block:
                    raise InvalidArgumentError("the local file changed while it was being read")
                digest.update(block)
                left -= len(block)
            while True:
                if cancel is not None and cancel.is_set():
                    raise TransferCancelled(f"upload of {path} cancelled at {offset} of {total} bytes", upload_id, offset)
                part = f.read(min(_WRITE_PART, total - offset))
                if len(part) != min(_WRITE_PART, total - offset):
                    raise InvalidArgumentError("the local file changed while it was being read")
                final = offset + len(part) == total
                try:
                    out = self._sb._client.request(
                        "PUT",
                        self._url("/content", {
                            "path": path, "upload_id": upload_id, "offset": offset, "final": final,
                            "if_absent": if_absent, "if_sha256": if_sha256, "mode": mode,
                        }),
                        _raw=part,
                    )
                except InvalidArgumentError:
                    raise
                except SistemoError as e:
                    # A 4xx other than a rate limit is an answer; anything else
                    # left the upload where it was, and it can go on.
                    status = getattr(e, "status", 0)
                    if 400 <= status < 500 and status != 429:
                        raise
                    raise TransferError(f"upload of {path} stopped at {offset} of {total} bytes: {e}", upload_id, offset) from e
                digest.update(part)
                offset += len(part)
                if on_progress is not None:
                    on_progress(offset, total)
                if final:
                    break
        info = FileInfo._of(out.get("file"))
        if info.sha256 != digest.hexdigest():
            raise FileIntegrityError(f"{path}: the file written does not have the hash of the data sent")
        return info

    def download(
        self,
        path: str,
        local_path: "str | os.PathLike",
        *,
        expected_sha256: str | None = None,
        on_progress: "Callable[[int, int], None] | None" = None,
        cancel: "threading.Event | None" = None,
    ) -> str:
        """Download a file of any size without loading it; returns its SHA-256.

        The local file appears complete or not at all. ``on_progress(received,
        total)`` is called after each part; it starts over if the file in the
        sandbox changes.
        """
        target = os.path.abspath(os.fspath(local_path))
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".sistemo-part-")
        try:
            with os.fdopen(fd, "wb") as f:
                for _ in range(_READ_TRIES):
                    f.seek(0)
                    f.truncate()
                    digest = hashlib.sha256()
                    got = 0
                    try:
                        for chunk, size in self._chunks(path):
                            if cancel is not None and cancel.is_set():
                                raise TransferCancelled(f"download of {path} cancelled")
                            f.write(chunk)
                            digest.update(chunk)
                            got += len(chunk)
                            if on_progress is not None:
                                on_progress(got, size)
                        break
                    except _Changed:
                        continue
                else:
                    raise FileChangedError(f"{path} kept changing while it was read")
            if expected_sha256 is not None and digest.hexdigest() != expected_sha256.lower():
                raise FileIntegrityError(f"{path} does not have the expected sha256")
            umask = os.umask(0)  # mkstemp makes 0600; a download gets an ordinary file's mode
            os.umask(umask)
            os.chmod(tmp, 0o666 & ~umask)
            os.replace(tmp, target)
        except BaseException:
            os.unlink(tmp)
            raise
        return digest.hexdigest()

    # --- many small files ----------------------------------------------------

    def _batch(self, ops: "list[dict]") -> "list[BatchResult]":
        out = self._sb._client.request("POST", self._url("/batch", {}), {"ops": ops}).get("results")
        if not isinstance(out, list) or len(out) != len(ops):
            raise SistemoError("invalid batch response: not one result per file")
        return [
            BatchResult(
                path=r["path"], ok=r["ok"], attempted=r["attempted"], code=r.get("code"), detail=r.get("detail"),
                sha256=r.get("sha256"),
                data=base64.b64decode(r.get("data") or "") if r["ok"] and op["op"] == "read" else None,
            )
            for op, r in zip(ops, out)
        ]

    def write_files(self, files: "list[dict]") -> "list[BatchResult]":
        """Write many small files in few requests: ``[{"path": …, "data": …}]``.

        One result per file, in order. Not a transaction: check each ``ok``.
        Missing parent directories are created. A file over 4 MiB needs
        :meth:`write` or :meth:`upload`.
        """
        items = []
        for f in files:
            data = f["data"].encode("utf-8") if isinstance(f["data"], str) else bytes(f["data"])
            if len(data) > _BATCH_BYTES:
                raise InvalidArgumentError(f"{f['path']} is over 4 MiB — use write or upload")
            items.append((f["path"], data))
        results = self._write_batches(items)
        missing = [i for i, r in enumerate(results) if r.code == "file_not_found"]
        if missing:
            for parent in sorted({items[i][0].rstrip("/").rpartition("/")[0] for i in missing} - {""}):
                try:
                    self._mkdir(parent)
                except (FileExistsError, NotADirectoryError):
                    pass  # something in the way: the second try reports it per file
            for i, r in zip(missing, self._write_batches([items[i] for i in missing])):
                results[i] = r
        return results

    def _write_batches(self, items: "list[tuple[str, bytes]]") -> "list[BatchResult]":
        results: list[BatchResult] = []
        ops: list[dict] = []
        size = 0
        for path, data in items:
            if ops and (len(ops) == _BATCH_OPS or size + len(data) > _BATCH_BYTES):
                results += self._batch(ops)
                ops, size = [], 0
            ops.append({"op": "write", "path": path, "data": base64.b64encode(data).decode("ascii")})
            size += len(data)
        return results + self._batch(ops) if ops else results

    def read_files(self, paths: "list[str]") -> "list[BatchResult]":
        """Read many small files in few requests; one result per file, in order.

        A file too large for a batch comes back with code ``file_too_large``.
        """
        results: list[BatchResult] = []
        left = list(paths)
        while left:
            page = self._batch([{"op": "read", "path": p} for p in left[:_BATCH_OPS]])
            # A file that only lacked room is asked for again in the next batch.
            # The first of a batch had all the room there is, so this ends.
            full = next((i for i, r in enumerate(page) if i and r.code == "file_too_large"), len(page))
            results += page[:full]
            left = left[full:]
        return results

    # --- directories ---------------------------------------------------------

    def _tar(self, script: str, timeout: int) -> None:
        r = self._sb.run(script, timeout=timeout)
        if not r.ok:
            raise SistemoError(f"tar in the sandbox failed (exit {r.exit_code}): {r.stderr.strip()[-500:]}")

    def upload_dir(self, local_dir: "str | os.PathLike", path: str, *, timeout: int = 3600) -> None:
        """Upload a directory's contents into ``path`` (created if missing).

        Packs a tar.gz locally, uploads it and unpacks it with the sandbox's own
        ``tar``. Existing files are overwritten, others are left alone.
        """
        if not os.path.isdir(local_dir):
            raise InvalidArgumentError(f"{os.fspath(local_dir)} is not a directory")
        remote = f"/var/tmp/.sistemo-{uuid.uuid4()}.tar.gz"
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, "a.tar.gz")
            with tarfile.open(archive, "w:gz", compresslevel=1) as tar:
                tar.add(local_dir, arcname=".")
            try:
                self.upload(archive, remote)
                dest = shlex.quote(path)
                self._tar(f"mkdir -p -- {dest} && tar -xzf {remote} --no-same-owner -C {dest}", timeout)
            finally:
                self._forget(remote)

    def download_dir(
        self, path: str, local_dir: "str | os.PathLike", *, timeout: int = 3600, max_bytes: int = _DIR_BYTES
    ) -> str:
        """Download a directory's contents into ``local_dir``; returns the
        archive's SHA-256.

        ⚠ The archive comes from the sandbox, so it is unpacked with Python's
        ``data`` filter: nothing is written outside ``local_dir``, no devices, no
        links leading out. An archive holding more than ``max_bytes`` (5 GiB) or
        100,000 entries is refused before anything is written. Needs a Python that has that filter (3.12, or a
        security release of 3.9 to 3.11).
        """
        if not hasattr(tarfile, "data_filter"):
            raise SistemoError("this Python cannot unpack an untrusted archive safely — update it to a current release")
        remote = f"/var/tmp/.sistemo-{uuid.uuid4()}.tar.gz"
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, "a.tar.gz")
            try:
                self._tar(f"tar -czf {remote} -C {shlex.quote(path)} .", timeout)
                digest = self.download(remote, archive)
            finally:
                self._forget(remote)
            # ⚠ A refusal must leave nothing behind (0.4.1): a directory this call
            # created goes again; one that existed is never touched before the
            # whole archive has been checked (see _unpack).
            created = not os.path.exists(local_dir)
            try:
                self._unpack(archive, local_dir, max_bytes)
            except BaseException as e:
                if created and os.path.isdir(local_dir):
                    shutil.rmtree(local_dir, ignore_errors=True)
                if isinstance(e, (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile)):
                    raise SistemoError(f"refused to unpack the sandbox's archive: {e}") from e
                raise
        return digest

    @staticmethod
    def _unpack(archive: str, local_dir: "str | os.PathLike", max_bytes: int) -> None:
        with tarfile.open(archive, "r:gz") as tar:
            total = 0
            for n, member in enumerate(tar, 1):
                # ⚠ Checked before reading on: the next header lies past this
                # member's data, which has to be decompressed to get there.
                total += max(member.size, 0)
                if n > _DIR_ENTRIES or total > max_bytes:
                    raise SistemoError(
                        f"refused to unpack the sandbox's archive: more than {max_bytes} bytes or {_DIR_ENTRIES} entries"
                    )
                # The data filter's verdict on every member BEFORE anything is
                # written, so a bad member late in the archive cannot leave the
                # earlier ones extracted (raises tarfile.FilterError).
                tarfile.data_filter(member, os.path.abspath(local_dir))
            os.makedirs(local_dir, exist_ok=True)
            tar.extractall(local_dir, filter="data")

    def _forget(self, remote: str) -> None:
        try:
            self.remove(remote)
        except SistemoError:
            pass  # already gone, or the sandbox is; it is in /var/tmp either way

    # --- look ----------------------------------------------------------------

    def get_info(self, path: str) -> FileInfo:
        """Describe a path. A symbolic link is described itself, not its target."""
        return FileInfo._of(self._sb._client.request("GET", self._url("/stat", {"path": path})))

    def exists(self, path: str) -> bool:
        """Whether anything is at ``path``.

        ⚠ False only for a missing file. A missing sandbox still raises.
        """
        try:
            self.get_info(path)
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

    def make_dir(self, path: str, *, mode: "str | None" = None) -> bool:
        """Create a directory and its parents. False if it already exists.

        A file at that path raises :class:`~sistemo.errors.FileExistsError`.
        """
        existed = self.exists(path)
        self._mkdir(path, mode)  # also when it exists: this is what tells a file from a directory
        return not existed

    def _mkdir(self, path: str, mode: "str | None" = None) -> None:
        body: dict = {"path": path, "parents": True}
        if mode is not None:
            body["mode"] = mode
        self._sb._client.request("POST", self._url("/mkdir", {}), body)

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

    # --- signed URLs ---------------------------------------------------------

    def _signed(self, path: str, op: str, expires_in: int, if_sha256: "str | None" = None) -> str:
        body: dict = {"path": path, "op": op, "expires_in": expires_in}
        if if_sha256 is not None:
            body["if_sha256"] = if_sha256
        out = self._sb._client.request("POST", self._url("/url", {}), body)
        if not out.get("url"):
            raise SistemoError("invalid response: no url")
        return str(out["url"])

    def download_url(self, path: str, expires_in: int = 900, *, if_sha256: "str | None" = None) -> str:
        """A URL that downloads this one file with a plain GET and no API key.

        It works once, for ``expires_in`` seconds (at most 3600), while the
        sandbox keeps running. Whoever has it can use it, and a program that
        previews links may spend it. It also ends when the API key that made it is
        revoked.

        With ``if_sha256`` the URL delivers exactly that content or fails, even if
        something in the sandbox replaces the file first.
        """
        return self._signed(path, "download", expires_in, if_sha256)

    def upload_url(self, path: str, expires_in: int = 900) -> str:
        """Like :meth:`download_url`, for one PUT of up to 32 MiB to ``path``."""
        return self._signed(path, "upload", expires_in)
