"""The Sandbox abstraction — a real isolated Firecracker microVM."""

from __future__ import annotations

import time
import uuid
import warnings
from dataclasses import dataclass
from typing import Callable, Iterator

from ._client import _RETRY_STATUSES, Client, Page, _check_idempotency_key, _qs, _seg, retry_delay
from .errors import (
    APIError,
    ExecStartUnconfirmed,
    MachineTimeout,
    InvalidArgumentError,
    NotFoundError,
    SistemoError,
    _InvalidArgumentTypeError,
)
from .files import Files
from .desktop import Desktop
from .previews import Preview, Previews, create_preview
from .jobs import Job

# After a POST /execs whose ACK was lost, GET of the minted id retries 404 for
# this long. The API can 404 for 0.2–0.5 s while still accepting the request;
# a single GET treated that as "nothing started" while the command finished.
#
# Never re-POST — even with the same id — once the request body may have
# left this process. The minted exec_id is the handle we already hold: GET it.
# Tests set both to 0 so a genuine miss stays fast.
_START_LOOKUP_SECONDS = 3.0
_START_LOOKUP_INTERVAL = 0.2

# States that will not become running by polling. stop/error fail immediately;
# the others are the same fact (the machine is going away, or already gone).
_WAIT_FAIL = frozenset(
    {"stopped", "stopping", "error", "destroyed", "destroying"}
)


@dataclass
class ExecResult:
    """The result of running a command in a sandbox."""

    exit_code: int
    stdout: str
    stderr: str
    truncated: bool = False
    request_id: str | None = None
    #: The machine could not account for this command.
    #:
    #: ⚠ When this is true, :attr:`exit_code` is a PLACEHOLDER (-1) and means
    #: nothing — we can say neither that the command ran nor that it did not.
    #: Without this flag a machine that died mid-command was indistinguishable
    #: from a command that genuinely exited -1.
    lost: bool = False
    #: The machine ran out of memory and the kernel killed this command (or
    #: something it started) — usually exit code 137. Give it more memory, or
    #: make it use less; re-running as-is will likely hit the same wall.
    oom_killed: bool = False

    @property
    def ok(self) -> bool:
        """True only for a command that finished and exited 0.

        A lost command is never ok — we do not know that it worked.
        """
        return self.exit_code == 0 and not self.lost



def _from_the_edge(e: APIError) -> bool:
    """A 5xx whose body is not the API's JSON error: a proxy's answer, not the API's.

    The API answers every error with a JSON object carrying ``code`` and
    ``detail``; a proxy or the edge answers with HTML or nothing.
    """
    api_body = bool(e.code) or bool(e.body.get("detail"))
    return (
        e.status >= 500
        and e.status != 501
        and not api_body
        and not isinstance(e, ExecStartUnconfirmed)
    )


def _client_for(api_key: str | None, base_url: str | None, rate_limit_wait: float | None) -> Client:
    if rate_limit_wait is None:
        return Client(api_key=api_key, base_url=base_url)
    return Client(api_key=api_key, base_url=base_url, rate_limit_wait=rate_limit_wait)


class Sandbox:
    """An isolated microVM you can run code in.

    Creating a Sandbox provisions a real microVM (this blocks until it boots).
    Use it as a context manager so it's always cleaned up::

        from sistemo import Sandbox

        with Sandbox() as sb:
            r = sb.run("python3 -c 'print(2 + 2)'")
            print(r.stdout, r.exit_code)
    """

    def __init__(
        self,
        *,
        client: Client | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        rate_limit_wait: float | None = None,
        name: str = "",
        vcpus: int = 1,
        memory_mb: int | None = None,
        rootfs_size_gb: int = 10,
        stack: str = "base",
        metadata: dict | None = None,
        root_volume_id: str = "",
        snapshot_id: str = "",
        idempotency_key: str | None = None,
        network: str | None = None,
        allow: list[str] | None = None,
        secrets: list[str] | None = None,
        volumes: list[str] | None = None,
        ephemeral: bool | None = None,
    ):
        """Create a machine.

        ``network="locked"`` limits outbound traffic to the hosts in ``allow``
        (HTTP and HTTPS only; an empty list means no outbound access). Omit it
        for the default open network. Creating from a ``root_volume_id`` whose
        machine was locked needs an explicit ``network``.

        ``snapshot_id`` creates the machine from a snapshot's disk (a clone; the
        snapshot stays). It cannot be combined with ``root_volume_id``.

        ``volumes`` attaches existing data volumes (their ids, up to 4) before the
        first boot: the first is ``/dev/vdb``, the next ``/dev/vdc``. The machine is
        placed where they are, so they must be detached and on one host (a 409
        otherwise). They are already formatted: ``mkdir -p /data && mount /dev/vdb /data``.
        They stay when the sandbox is closed; end writes with ``sync``.

        ``ephemeral`` is for the free plan, whose machines run for a limited time
        each day. ``True``, the default there, deletes the machine and its disk when
        the time ends; data volumes stay. ``False`` keeps it: it is stopped, and can
        be started the next day. The free plan keeps one machine
        (:class:`~sistemo.errors.QuotaExceededError` for a second). It has no effect
        on a paid account. See also :meth:`keep`.

        ``rate_limit_wait`` is how many seconds a call waits out a 429 (120 by
        default), a person's control of the desktop included. For a ``client`` you
        made yourself, set it there.

        ``secrets`` binds secrets by name; each becomes an environment variable
        of that name in this machine's commands. A **box** secret's variable
        holds the value, so code on the machine can read it. A **proxy** secret's
        variable holds a placeholder (``sist_ph_…``): the real value is added only
        on HTTPS to the secret's hosts, so a proxy secret needs
        ``network="locked"`` with those hosts in ``allow``. Do not set
        ``SSL_CERT_FILE``, ``REQUESTS_CA_BUNDLE``, ``CURL_CA_BUNDLE`` or
        ``NODE_EXTRA_CA_CERTS`` in a command's ``env`` on such a machine — the
        server sets them so HTTPS clients trust the machine's own CA.
        """
        _check_network_args(network, allow)
        if isinstance(volumes, str):
            # A bare string would be sent as single characters.
            raise _InvalidArgumentTypeError('volumes must be a list of volume ids, e.g. [vol["id"]]')
        if memory_mb is None and not (snapshot_id or root_volume_id):
            # The desktop's measured floor is 2 GB (three heavy pages leave ~1.1 GB
            # free; on 1 GB, 165 MB). Every other image keeps 1 GB, which the free
            # plan's per-machine maximum also allows.
            memory_mb = 2048 if stack == "desktop" else 1024
        self._client = client or _client_for(api_key, base_url, rate_limit_wait)
        body: dict = {
            "name": name,
            "vcpus": vcpus,
            "rootfs_size_gb": rootfs_size_gb,
            "stack": stack,
            "metadata": metadata or {},
        }
        # Only the API knows which image a snapshot or a kept disk holds, so it
        # picks the memory: 2 GB for a desktop. Until 0.5.2 this sent 1 GB, and a
        # desktop's clone ran short of memory with a few pages open.
        if memory_mb is not None:
            body["memory_mb"] = memory_mb
        # Boot from an existing (detached/preserved) root volume instead of a
        # fresh template clone. Size/stack come from the volume.
        if root_volume_id:
            body["root_volume_id"] = root_volume_id
        if snapshot_id:
            body["snapshot_id"] = snapshot_id
        # ⚠ Sent only when given: a create without them is byte-for-byte the
        # request 0.1.x made, so the open default stays the server's default.
        if network is not None:
            body["network"] = network
        if allow is not None:
            body["allow"] = list(allow)
        if secrets:
            body["secrets"] = list(secrets)
        if volumes:
            body["volumes"] = list(volumes)
        if ephemeral is not None:
            if not isinstance(ephemeral, bool):
                raise _InvalidArgumentTypeError("ephemeral must be True or False")
            body["ephemeral"] = ephemeral
        # Stable key for this create so client/network retries cannot double-boot.
        # ⚠ `is None`, not `or`: "" must reach the check and be refused, as in
        # Client(); `or` replaced it with a fresh key, so a create the caller
        # meant to make retry-safe silently was not.
        _check_idempotency_key(idempotency_key)
        key = str(uuid.uuid4()) if idempotency_key is None else idempotency_key
        machine = self._client.request(
            "POST", "/v1/machines", body, idempotency_key=key
        )
        mid = machine.get("id") if isinstance(machine, dict) else None
        if not mid:
            raise APIError(
                502,
                "create machine response missing id — refusing to continue",
                code="invalid_create_response",
            )
        if machine.get("state") == "error":
            # ⚠ A create that failed half way keeps its idempotency key, so the retry
            # is answered 201 with that same failed machine. It never runs anything.
            raise APIError(
                502,
                f"machine {mid} could not be created and is in the error state. Nothing runs on it: "
                "create a new one, and quote this id if you contact support",
                code=str(machine.get("error_code") or "create_failed"),
                body=machine,
            )
        self.id: str = str(mid)
        self.state: str = str(machine.get("state", "") or "")
        self.root_volume_id: str = root_volume_id
        self._create_idempotency_key = key
        self.network: str = "open"
        self.allow: list[str] = []
        #: Deleted when the free plan's daily time ends. Always False on a paid account.
        self.ephemeral: bool = False
        self.secrets = _Secrets(self)
        self.files = Files(self)
        self.previews = Previews(self)
        self.desktop = Desktop(self)
        self._apply_machine(machine)

    @classmethod
    def connect(
        cls,
        machine_id: str,
        *,
        client: Client | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        rate_limit_wait: float | None = None,
    ) -> "Sandbox":
        """Re-attach to an existing machine — after a crash, or from a stored id.

        One ``GET /v1/machines/{id}``. Does **not** provision a new microVM
        and does **not** wait for ``running``. A machine that is still
        starting is returned as-is; call :meth:`wait` before :meth:`run`.
        A missing machine is :class:`~sistemo.errors.NotFoundError`.
        """
        if not machine_id:
            raise InvalidArgumentError("machine id is required")
        c = client or _client_for(api_key, base_url, rate_limit_wait)
        rec = c.request("GET", f"/v1/machines/{_seg(machine_id)}")
        mid = rec.get("id") if isinstance(rec, dict) else None
        if not mid:
            raise APIError(
                502,
                "machine response missing id — refusing to continue",
                code="invalid_machine_response",
            )
        self = object.__new__(cls)
        self._client = c
        self.id = str(mid)
        self.state = str(rec.get("state", "") or "")
        self.root_volume_id = str(rec.get("root_volume_id") or "")
        self._create_idempotency_key = ""
        self.network = "open"
        self.allow = []
        self.ephemeral = False
        self.secrets = _Secrets(self)
        self.files = Files(self)
        self.previews = Previews(self)
        self.desktop = Desktop(self)
        self._apply_machine(rec)
        return self

    def preview(
        self,
        port: int,
        *,
        expires_in: int = 3600,
        public: bool = False,
        allow_cidrs: "list[str] | None" = None,
    ) -> Preview:
        """A private, expiring HTTPS link to ``port`` inside this running sandbox.

        Your app may listen on ``localhost`` or ``0.0.0.0``. Open ``link.url`` in a
        browser (a new tab, not an iframe); programs send ``link.token`` as the
        ``X-Sistemo-Preview-Token`` header to ``https://{link.host}/``. The token
        is shown once. ``expires_in`` is 60 to 86400 seconds (default an hour).
        The link is revoked when the sandbox stops; a restarted sandbox needs a
        new one.

        ⚠ Your app sees every visitor as ``127.0.0.1``: turn off anything that
        trusts localhost (a debug console, an admin page without a login) before
        sharing a link.

        ``public=True`` needs no token; it is for paid accounts
        (:class:`~sistemo.errors.PublicPreviewRequiresPaymentError` otherwise).

        ``allow_cidrs`` limits who may open the link: up to 20 CIDRs or single
        addresses, IPv4 or IPv6 (``["203.0.113.0/24", "2001:db8::/48"]``). A
        visitor from anywhere else is refused (403) even with the token.
        """
        return create_preview(self, port, expires_in=expires_in, public=public, allow_cidrs=allow_cidrs)

    def run(
        self,
        script: str,
        timeout: int = 120,
        *,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        on_stdout: Callable[[str], object] | None = None,
        on_stderr: Callable[[str], object] | None = None,
    ) -> ExecResult:
        """Run a shell command/script inside the sandbox and return its output.

        This is start + wait on a guest job (``POST /execs``). The default
        ``timeout`` is 120 seconds; the ceiling is 24 hours. A proxy between you
        and the API never holds the connection for the whole command.

        ``on_stdout`` and ``on_stderr`` are called with each new piece of text while
        the command runs (``on_stdout=print``); the result still has all of it. A
        piece is not a line. They run in the calling thread, one at a time. If one
        raises, the command is cancelled and the error is yours.

        ``env`` and ``cwd`` are sent only when set, so option-less starts still
        work on older guest agents. HTTP 5xx and dropped connections on
        start are **not** retried (replaying would re-run the script). A ``429``
        is waited out: the API refused it before anything ran. A dropped
        start is recovered by GET of the minted id (404 is retried for a few
        seconds — the API can 404 while still accepting the POST). If start is
        unconfirmed, this still waits on that id. If the machine stops while
        waiting, this returns ``lost=True`` rather than raising 409.
        """
        eid = str(uuid.uuid4())
        try:
            job = self._start(script, timeout, eid, env, cwd, minted=True)
        except ExecStartUnconfirmed as e:
            try:
                job = self.job(eid)
            except SistemoError:
                raise e from None
        followed = job._follow({"stdout": on_stdout, "stderr": on_stderr})
        job.wait()
        # ⚠ -1 is a placeholder for "unknown", not a real status. `lost` is what
        # carries that fact; exit_code alone cannot, because -1 is also a status
        # a real command can exit with.
        code = -1 if job.exit_code is None else job.exit_code
        return ExecResult(
            exit_code=code,
            stdout=followed["stdout"] if "stdout" in followed else job.logs("stdout"),
            stderr=followed["stderr"] if "stderr" in followed else job.logs("stderr"),
            truncated=job.truncated,
            request_id=job.request_id,
            lost=job.lost,
            oom_killed=job.oom_killed,
        )

    def start(
        self,
        script: str,
        timeout: int = 120,
        *,
        exec_id: str | None = None,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> Job:
        """Start a command and return a handle without waiting.

        :meth:`run` is start + wait — use this when you want to stream, cancel,
        or reconnect. Same guest job, same timeout ceiling (24 hours).

        ⚠ You mint ``exec_id`` (a UUID is generated if you omit it). If the
        start response is lost, poll that id rather than starting again.
        Re-sending the same id raises :class:`~sistemo.errors.APIError` 409
        ``exec_id_in_use`` — nothing runs; use :meth:`job` to look the first one up.
        ``too_many_execs`` is :class:`~sistemo.errors.TooManyExecsError`: wait
        for a command to finish.

        ⚠ If this raises :class:`~sistemo.errors.ExecStartUnconfirmed`, the
        command **may be running**. The exception carries ``exec_id``; poll it
        with :meth:`job` rather than starting over. A dropped connection on
        POST is recovered the same way: GET that id (404 retried briefly),
        never re-POST.
        """
        if exec_id is not None and exec_id == "":
            # "" used to mean "mint one" here and "send it" in JS. Neither is a
            # choice anyone makes on purpose: refuse it, before anything is sent.
            raise InvalidArgumentError("exec_id must not be empty — omit it to have one generated")
        return self._start(script, timeout, exec_id or str(uuid.uuid4()), env, cwd,
                           minted=exec_id is None)

    def _start(
        self,
        script: str,
        timeout: int,
        eid: str,
        env: dict[str, str] | None,
        cwd: str | None,
        *,
        minted: bool,
    ) -> Job:
        body: dict = {"exec_id": eid, "script": script, "timeout_sec": timeout}
        if env:
            body["env"] = env
        if cwd:
            body["cwd"] = cwd
        try:
            rec = self._client.request(
                "POST",
                f"/v1/machines/{_seg(self.id)}/execs",
                body,
                max_retries=0,
            )
        except APIError as e:
            # Every definite answer stands — a 409 included — when YOU chose the
            # id: exec_id_in_use then means you reused it, and handing back the
            # old job silently dropped the new command (0.2.4).
            # ⚠ An id this SDK minted (a fresh UUID nobody else holds) is
            # different: a 409 for it can only be this very start, already
            # accepted on a path that delivered the request twice. That job is
            # ours, so look it up instead of reporting a failure for a command
            # that is running.
            if minted and e.status == 409 and e.code == "exec_id_in_use":
                return self._job_after_unconfirmed_start(eid, e)
            # ⚠ A 5xx whose body is not the API's JSON error came from
            # something between us and the API — a proxy or the edge (502, 504,
            # 520-524). It is not an answer about the command: the guest may
            # have started it before the reply was lost. Treat it like a dropped
            # connection. A coded 5xx (no_host_available, …) is the API's own
            # definite answer and still raises; 501 means the guest cannot run
            # async commands at all.
            if _from_the_edge(e):
                if minted:
                    return self._job_after_unconfirmed_start(eid, e)
                raise ExecStartUnconfirmed(
                    e.status,
                    "no answer from the API while starting; the command may be running",
                    None,
                    {"exec_id": eid},
                    request_id=e.request_id,
                ) from e
            raise
        except InvalidArgumentError:
            # ⚠ Refused before anything was sent — never "may be running".
            raise
        except SistemoError as e:
            # Connection / timeout / invalid JSON. The POST is not retried
            # (no Idempotency-Key); the minted id is how we find out whether
            # the guest accepted it.
            # ⚠ Only for an id THIS SDK minted. A caller-chosen id may already
            # name an older job (a reused id): looking it up returned that job as
            # if it were this start, and the new command — which may never have
            # run — was reported finished. Say it may be running, with the id.
            if not minted:
                raise ExecStartUnconfirmed(
                    503,
                    "connection dropped while starting; the command may be running",
                    None,
                    {"exec_id": eid},
                    request_id=getattr(e, "request_id", None) or getattr(self._client, "last_request_id", None),
                ) from e
            return self._job_after_unconfirmed_start(eid, e)
        return Job(self, rec)

    def _job_after_unconfirmed_start(
        self, eid: str, original: BaseException
    ) -> Job:
        """GET the minted id after a POST whose outcome we cannot trust.

        Found → that job. 404 is retried for a few seconds (the API can 404
        while still accepting the POST). After that, 404 → the original error
        (nothing started). Any other GET failure → :class:`ExecStartUnconfirmed`
        so the caller has the handle. Never re-POST — even with the same id —
        because the body may already be in flight.
        """
        # Capture before GET overwrites last_request_id.
        post_rid = getattr(original, "request_id", None) or getattr(
            self._client, "last_request_id", None
        )
        deadline = time.monotonic() + _START_LOOKUP_SECONDS
        while True:
            try:
                rec = self._client.request(
                    "GET", f"/v1/machines/{_seg(self.id)}/execs/{_seg(eid)}"
                )
            except NotFoundError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise original from None
                time.sleep(min(_START_LOOKUP_INTERVAL, remaining))
                continue
            except SistemoError:
                raise ExecStartUnconfirmed(
                    503,
                    "connection dropped while starting; the command may be running",
                    None,
                    {"exec_id": eid},
                    request_id=str(post_rid) if post_rid else None,
                ) from original
            return Job(self, rec)

    def job(self, exec_id: str) -> Job:
        """Re-attach to a job by id — after a crash, or after an unconfirmed start."""
        rec = self._client.request("GET", f"/v1/machines/{_seg(self.id)}/execs/{_seg(exec_id)}")
        return Job(self, rec)

    def jobs(self, limit: int = 100, *, cursor: str | None = None) -> Page:
        """List this sandbox's async jobs, newest first.

        Returns a :class:`~sistemo.Page` of :class:`~sistemo.jobs.Job`. Index it
        like a list; ``next_cursor`` is ``None`` on the last page. The guest
        keeps at most 64, so the default page holds them all. Walk every page
        with :meth:`iter_jobs`.
        """
        out = self._client.request(
            "GET",
            _qs(f"/v1/machines/{_seg(self.id)}/execs", limit=limit, cursor=cursor),
        )
        return Page(
            [Job(self, r) for r in (out.get("execs") or [])],
            out.get("next_cursor"),
        )

    def iter_jobs(self, *, limit: int | None = None) -> Iterator[Job]:
        """Yield every job on this sandbox, following ``next_cursor``."""
        cursor = None
        page_limit = 100 if limit is None else limit
        while True:
            page = self.jobs(page_limit, cursor=cursor)
            yield from page
            nxt = page.next_cursor
            if not nxt or nxt == cursor:
                return
            cursor = nxt

    def _apply_machine(self, rec: dict) -> None:
        """Copy state (and a root volume id, when the API sent one) onto this instance.

        ⚠ A response that omits ``root_volume_id`` must not clear the one we
        already hold: an API from before 2026-12-19 does not send it, and
        then the value from the create option is
        the only copy until a later response names one.
        """
        if not isinstance(rec, dict):
            return
        if rec.get("state"):
            self.state = str(rec["state"])
        if rec.get("root_volume_id"):
            self.root_volume_id = str(rec["root_volume_id"])
        if rec.get("network"):
            self.network = str(rec["network"])
        if isinstance(rec.get("allow"), list):
            self.allow = [str(h) for h in rec["allow"]]
        if isinstance(rec.get("secrets"), list):
            self.secrets._names = [str(n) for n in rec["secrets"]]
        if isinstance(rec.get("ephemeral"), bool):
            self.ephemeral = rec["ephemeral"]

    def set_network(self, network: str, allow: list[str] | None = None) -> "Sandbox":
        """Replace this machine's outbound policy
        (``POST /v1/machines/{id}/network``).

        ``allow`` is the WHOLE new list — ``set_network("locked")`` with no
        ``allow`` leaves the machine with no outbound access at all. A running
        machine changes in place; a stopped one gets the policy at its next
        start.

        The call is a full replace, so it is retried on a dropped connection or
        a 5xx/429. If it still fails, ``sb.network`` / ``sb.allow`` keep the OLD
        policy even though the host may already have the new one (a 503 "the
        new policy is installed but its secrets could not be delivered", or a
        409 "changed state"): send the same call again — it converges.
        """
        _check_network_args(network, allow)
        body = {"network": network, "allow": list(allow or [])}
        # ⚠ An Idempotency-Key only so the client may retry: the server ignores
        # it on this route, and re-sending a whole-list replace is harmless.
        self._apply_machine(
            self._client.request("POST", f"/v1/machines/{_seg(self.id)}/network", body,
                                 idempotency_key=str(uuid.uuid4()))
        )
        return self

    def keep(self) -> "Sandbox":
        """Keep this machine when the free plan's daily time ends
        (``PATCH /v1/machines/{id}``).

        It is then stopped instead of deleted, and :meth:`boot` starts it the next
        day. The free plan keeps one machine:
        :class:`~sistemo.errors.QuotaExceededError` when another is kept already.
        ⚠ It does not stop :meth:`close`, or the end of a ``with`` block, from
        deleting the machine.
        """
        # Safe to send twice, so it is retried like a create.
        self._apply_machine(
            self._client.request("PATCH", f"/v1/machines/{_seg(self.id)}", {"ephemeral": False},
                                 idempotency_key=str(uuid.uuid4()))
        )
        return self

    def egress(self, action: str | None = None, limit: int | None = None) -> dict:
        """Hosts this locked machine reached or was refused, newest first
        (``GET /v1/machines/{id}/egress/activity``).

        Returns ``{"activity": [{"host", "action", "at"}], "complete": bool}``.
        ``complete`` is false when rows may be missing — always so for an open
        or stopped machine. ``action`` filters to ``"allowed"`` or ``"blocked"``.
        """
        return self._client.request(
            "GET", _qs(f"/v1/machines/{_seg(self.id)}/egress/activity", action=action, limit=limit)
        )

    def refresh(self) -> "Sandbox":
        """Re-read this machine (``GET /v1/machines/{id}``)."""
        self._apply_machine(self._client.request("GET", f"/v1/machines/{_seg(self.id)}"))
        return self

    def stop(self) -> "Sandbox":
        """Power this machine off (``POST /v1/machines/{id}/stop``).

        Attaching or detaching a volume requires the machine to be stopped.
        """
        self._apply_machine(
            self._client.request("POST", f"/v1/machines/{_seg(self.id)}/stop")
        )
        self.desktop._ready = False  # a new boot draws a new desktop: wait for it again
        return self

    def boot(self) -> "Sandbox":
        """Power this machine on (``POST /v1/machines/{id}/start``).

        ⚠ This is not :meth:`start`. ``start(script)`` starts a command inside
        the guest. ``boot()`` starts the machine itself, after :meth:`stop`.
        """
        self._apply_machine(
            self._client.request("POST", f"/v1/machines/{_seg(self.id)}/start")
        )
        self.desktop._ready = False  # a new boot draws a new desktop: wait for it again
        return self

    def wait(self, timeout: float, *, poll_interval: float = 1.0) -> "Sandbox":
        """Poll ``GET /v1/machines/{id}`` until ``state`` is ``running``.

        ``timeout`` is required (seconds). :meth:`connect` does not wait, so a
        machine that is still ``pending``, ``provisioning``, or ``starting``
        makes the next :meth:`run` raise
        :class:`~sistemo.errors.MachineNotRunningError` unless you wait here
        first. Create already returns a running machine; this does not change
        that.

        A machine that is ``stopped``, ``stopping``, ``error``, ``destroyed``,
        or ``destroying`` fails immediately. Waiting will not start it. Call
        :meth:`boot` to power a stopped machine on.

        Raises :class:`~sistemo.errors.MachineTimeout` when the deadline
        passes first. The machine is left as the last poll saw it.
        """
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise SistemoError("wait() requires a deadline in seconds")
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            # Refresh before sleeping. A machine that is already running must
            # not pay a poll interval, and a stopped one must not sit until
            # the deadline.
            self.refresh()
            if self.state == "running":
                return self
            if self.state in _WAIT_FAIL:
                raise SistemoError(
                    f"machine {self.id} is {self.state} — waiting will not start it"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MachineTimeout(
                    f"machine {self.id} is still {self.state} after {timeout}s"
                )
            time.sleep(min(poll_interval, remaining))

    def create_snapshot(self, name: str, *, wait: bool = False, timeout: float = 60) -> dict:
        """Snapshot this machine's root volume (``POST /v1/machines/{id}/snapshots``).

        The answer can come while the snapshot is still ``creating``. With
        ``wait=True`` this returns once it is ``ready`` to restore or to create a
        machine from. It raises :class:`~sistemo.errors.SistemoError` when the
        snapshot failed, or is not ready after ``timeout`` seconds; the message
        names the snapshot, which still exists.
        """
        snap = self._client.request(
            "POST", f"/v1/machines/{_seg(self.id)}/snapshots", {"name": name}
        )
        deadline = time.monotonic() + timeout
        while wait and snap.get("state") != "ready":
            if snap.get("state") != "creating":
                raise SistemoError(f"snapshot {snap.get('id')} is {snap.get('state')}, not ready")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SistemoError(f"snapshot {snap['id']} is still being created after {timeout}s")
            time.sleep(min(0.25, remaining))
            snap = self._client.get_snapshot(snap["id"])
        return snap

    def list_snapshots(
        self, *, cursor: str | None = None, limit: int | None = None
    ) -> Page:
        """List this machine's snapshots. Same paging contract as :meth:`Client.list_snapshots`."""
        out = self._client.request(
            "GET",
            _qs(f"/v1/machines/{_seg(self.id)}/snapshots", cursor=cursor, limit=limit),
        )
        return Page(out.get("snapshots") or [], out.get("next_cursor"))

    def restore_snapshot(self, snapshot_id: str) -> dict:
        """Roll back to a snapshot (``POST /v1/snapshots/{id}/restore``)."""
        return self._client.restore_snapshot(snapshot_id)

    def delete_snapshot(self, snapshot_id: str) -> dict:
        """Delete a snapshot (``DELETE /v1/snapshots/{id}``)."""
        return self._client.delete_snapshot(snapshot_id)

    def close(self, preserve_storage: bool = False, *, timeout: float | None = None) -> None:
        """Destroy the sandbox (and its disk unless ``preserve_storage``).

        Keeps trying until the machine is deleted — through rate limits (honouring
        ``Retry-After``), dropped connections and a machine still mid-transition —
        for up to ``timeout`` seconds (default :data:`CLOSE_TIMEOUT`, 120), whatever
        the client's ``max_retries``. A machine that is already gone counts as
        closed. Raises only when it truly could not delete it in time, or the API
        refused for a reason waiting cannot fix (e.g. it has snapshots).

        ⚠ Not the client's ordinary 2 retries: tearing down many machines in
        parallel needs more, and one that is not deleted keeps running and is billed.
        ``close()`` sits in ``finally`` blocks that nobody wraps in a retry.
        """
        query = "?preserve_storage=true" if preserve_storage else ""
        path = f"/v1/machines/{_seg(self.id)}{query}"
        deadline = _monotonic() + (CLOSE_TIMEOUT if timeout is None else max(0.0, timeout))
        attempt = 0
        while True:
            try:
                # ⚠ _rate_limit_wait=0: this loop waits out 429s itself, against
                # close()'s own deadline. Waiting inside request() too would ignore it.
                self._client.request("DELETE", path, max_retries=0, _rate_limit_wait=0)
                return
            except NotFoundError:
                return  # already deleted — e.g. an earlier attempt whose answer was lost
            except APIError as e:
                if not _close_should_wait(e):
                    raise
                last: SistemoError = e
                api_err: APIError | None = e
            except SistemoError as e:  # no answer: a DELETE is safe to repeat
                last, api_err = e, None
            delay = retry_delay(
                attempt, self._client.retry_backoff, self._client.retry_max_backoff, api_err
            )
            if _monotonic() + delay > deadline:
                raise last
            _sleep(delay)
            attempt += 1

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *_exc) -> None:
        try:
            self.close()
        except Exception as e:
            # Never mask the block's own error — but never hide a machine that is
            # still running either. This used to be a bare `pass`, so a failed
            # teardown left a billed machine with no trace in the program.
            warnings.warn(
                f"sistemo: could not delete machine {self.id} ({e}); it is still running "
                "and billed — call close() again or delete it in the dashboard",
                RuntimeWarning,
                stacklevel=2,
            )


#: How long :meth:`Sandbox.close` keeps trying to delete a machine, in seconds.
CLOSE_TIMEOUT = 120.0

# Seams for the close() tests, so they need not sleep.
_sleep = time.sleep
_monotonic = time.monotonic


def _close_should_wait(e: APIError) -> bool:
    """Whether a refused delete will succeed if close() waits and asks again:
    a rate limit or a server-side hiccup, or a machine still mid-transition (409
    invalid_state_transition — e.g. already being deleted, or still starting)."""
    if e.status in _RETRY_STATUSES:
        return True
    return e.status == 409 and getattr(e, "code", None) == "invalid_state_transition"


def _check_network_args(network: str | None, allow) -> None:
    """Refuse locally what the API would refuse, before anything is sent."""
    if network is not None and network not in ("open", "locked"):
        raise InvalidArgumentError(f'network must be "open" or "locked" (got {network!r})')
    if isinstance(allow, str):
        # A bare string would be iterated into single characters.
        raise _InvalidArgumentTypeError("allow must be a list of host names, e.g. [\"pypi.org\"]")
    if allow and network != "locked":
        raise InvalidArgumentError('allow only applies when network="locked"')


class _Secrets:
    """The secrets bound to a machine — by NAME; values are never readable.

    ``sb.secrets.bind("STRIPE_KEY")`` makes the secret available to this
    machine's next commands — its value for a box secret, a placeholder for a
    proxy secret (see ``Sandbox``); ``unbind`` removes it. Secrets themselves are
    created and rotated in the dashboard. Changes apply to the next command —
    one already running keeps the environment it started with.
    """

    def __init__(self, sandbox: "Sandbox"):
        self._sb = sandbox
        self._names: list[str] = []

    @property
    def names(self) -> list[str]:
        """Names bound to this machine, as last read from the API."""
        return list(self._names)

    def _set(self, bind: list[str], unbind: list[str]) -> list[str]:
        rec = self._sb._client.request(
            "POST", f"/v1/machines/{_seg(self._sb.id)}/secrets", {"bind": bind, "unbind": unbind}
        )
        self._sb._apply_machine(rec)
        return self.names

    def bind(self, *names: str) -> list[str]:
        """Bind secrets by name; returns the names now bound."""
        return self._set(list(names), [])

    def unbind(self, *names: str) -> list[str]:
        """Unbind secrets by name; returns the names now bound."""
        return self._set([], list(names))

    def __iter__(self):
        return iter(self._names)

    def __len__(self) -> int:
        return len(self._names)

    def __repr__(self) -> str:  # pragma: no cover
        return f"Secrets({self._names!r})"
