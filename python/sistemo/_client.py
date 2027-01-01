"""Thin HTTP client for the Sistemo control-plane API (stdlib only, no deps)."""

from __future__ import annotations

import base64
import http.client
import json
import os
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from typing import Any, Iterator, Mapping

from ._version import __version__
from .errors import APIError, InvalidArgumentError, SistemoError, api_error

def _seg(value: object) -> str:
    """One URL path segment for an id the caller passed in.

    An id is interpolated into a path like ``/v1/volumes/{id}``. Unencoded, an
    id of ``"../machines/<uuid>"`` or ``"x?y#z"`` would change which route the
    request reaches (some HTTP stacks resolve ``..`` before sending). Every
    character outside the unreserved set is percent-encoded, and ``.``, ``..``
    and the empty string — which encoding leaves meaningful — are refused.
    """
    text = str(value)
    if text in ("", ".", ".."):
        raise InvalidArgumentError(f"invalid id: {text!r}")
    return urllib.parse.quote(text, safe="")


# Honour Retry-After, but never sleep more than a minute on a single retry.
_RETRY_AFTER_CAP = 60.0


def parse_retry_after(value: str | None, cap: float | None = _RETRY_AFTER_CAP) -> float | None:
    """Seconds from a Retry-After header (delta-seconds or HTTP-date), capped at
    ``cap`` (60; ``None`` for no cap).

    ``None`` when the header is missing or unparseable. A date in the past is 0.
    """
    if cap is None:
        cap = float("inf")
    if not value:
        return None
    text = value.strip()
    try:
        secs = int(text)
    except ValueError:
        secs = None
    if secs is not None:
        if secs < 0:
            return None
        return float(min(secs, cap))
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delay = (dt - datetime.now(timezone.utc)).total_seconds()
        if delay < 0:
            return 0.0
        return float(min(delay, cap))
    except (TypeError, ValueError, OverflowError):
        return None


def retry_delay(
    attempt: int,
    backoff: float,
    max_backoff: float,
    err: APIError | None = None,
    rng=random.random,
) -> float:
    """Seconds to wait before the next attempt. Tests pass ``rng`` so they do not sleep."""
    base = min(max_backoff, backoff * (2**attempt))
    delay = base * (0.5 + rng())
    # Retry-After is honoured on a 503 as well as a 429: the API sends it on every
    # retryable 503 (a busy host, an unconfirmed answer), and ignoring it there
    # re-asked a host that had just said "not yet".
    if err is not None and err.status == 429 and err.retry_after is None:
        delay = max(delay, min(max_backoff, base))
    elif err is not None and err.status in (429, 503) and err.retry_after is not None:
        # Spread clients over up to half as long again as Retry-After: every
        # caller refused by the same limit is told the same number, and
        # waiting exactly that long brings them all back in the same instant.
        spread = err.retry_after * (1 + 0.5 * rng())
        delay = min(max(delay, spread), _RETRY_AFTER_CAP)
    return delay

DEFAULT_BASE_URL = "https://api.sistemo.io"

# Sent on every request. A real User-Agent is required: the default urllib UA
# (``Python-urllib/x.y``) is refused by the API (403).
USER_AGENT = f"sistemo-python/{__version__}"

# Transient HTTP statuses worth retrying (with care — see request()). 520 to 524 are the
# network in front of the API: it lost its connection, or got no answer in time.
_RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})


class Page(list):
    """One page of a keyset-paginated list.

    A list subclass so ``page[0]``, ``for item in page``, and ``== []`` keep
    working. ``next_cursor`` is ``None`` on the last page; pass it back as
    ``cursor=`` for the next one.
    """

    def __init__(self, items=(), next_cursor: str | None = None):
        super().__init__(items)
        self.next_cursor = next_cursor

    def __repr__(self) -> str:  # pragma: no cover
        return f"Page({list.__repr__(self)}, next_cursor={self.next_cursor!r})"


def _json_object(raw: bytes) -> Any:
    """Parse a 2xx JSON object. Empty body → {}. Anything else is a connection-class error.

    ⚠ ``json.loads`` on HTML (a proxy 200, a truncated body that still parsed as
    bytes) used to leak ``JSONDecodeError`` — not a :class:`SistemoError`, and
    GET did not retry. A 200 whose body is ``null`` or an array is the same
    class of lie: this API's 2xx bodies are objects.
    """
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise SistemoError(f"invalid JSON response: {e}") from e
    if not isinstance(parsed, dict):
        raise SistemoError("invalid JSON response: expected an object")
    return parsed


_READ_CHUNK = 64 * 1024

#: How long a read that answers JSON waits for its answer to START before it is
#: sent again on a new connection. The API answers these within 30 s or with an
#: error, so a longer silence is a dead connection: a network that changed under
#: an open one (a VPN, a laptop that moved, a NAT that forgot it) drops its
#: packets without closing it, and a status poll then hung for the whole
#: ``timeout``, two minutes, while a new connection would have worked at once.
_ANSWER_STARTS_WITHIN = 45.0
#: Reuse a kept-alive connection only if it has been idle less than this. The
#: edge closes idle client connections after minutes; replacing a connection
#: well before that keeps "the server closed it as we wrote" a rare event.
_KEEPALIVE_IDLE = 30.0
#: The same, for a call that is not safe to replay (a POST without an
#: Idempotency-Key, such as a command start).
_KEEPALIVE_IDLE_UNSAFE = 5.0


def _proxy_for(parts: urllib.parse.SplitResult) -> str | None:
    """The proxy the environment routes this URL through, or None."""
    proxy = urllib.request.getproxies().get(parts.scheme)
    if not proxy or urllib.request.proxy_bypass(parts.hostname or ""):
        return None
    return proxy if "://" in proxy else "http://" + proxy


def _read_by(resp: Any, deadline: float) -> bytes:
    """Read the whole body, raising ``socket.timeout`` once ``deadline`` passes.

    Each read is a single ``read1`` (at most one receive), the socket's timeout
    is narrowed to the time left before it, and the deadline is checked
    between reads — so a body that arrives slowly but steadily cannot outlast
    it. A body shorter than its Content-Length raises ``IncompleteRead``, as
    ``resp.read()`` does; reading in pieces would otherwise hide it.
    """
    inner = _http_response(resp)
    if inner is None:  # not an http.client response (a test double): plain read
        return resp.read()
    sock = _socket_of(inner)
    chunks = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("timed out reading the response body")
        if sock is not None:
            try:
                sock.settimeout(remaining)
            except OSError:
                # http.client closes the socket once the body is complete; the
                # read below then returns b"" and ends the loop.
                sock = None
        chunk = inner.read1(_READ_CHUNK)
        if not chunk:
            break
        chunks.append(chunk)
    data = b"".join(chunks)
    if inner.length:  # bytes promised by Content-Length that never came
        raise http.client.IncompleteRead(data, inner.length)
    # ⚠ On Python 3.9 and 3.10 read1() does not mark a Content-Length response
    # finished at its last byte. The next request on a kept-alive connection was
    # then SENT, and getresponse() raised ResponseNotReady instead of reading
    # the answer. Closing the response leaves a kept-alive socket open.
    inner.close()
    return data


def _http_response(resp: Any) -> http.client.HTTPResponse | None:
    """The http.client response itself, unwrapping an HTTPError."""
    if isinstance(resp, http.client.HTTPResponse):
        return resp
    fp = getattr(resp, "fp", None)
    return fp if isinstance(fp, http.client.HTTPResponse) else None


def _socket_of(resp: http.client.HTTPResponse) -> Any:
    """The socket under an http.client response, or None if it cannot be found."""
    raw = getattr(getattr(resp, "fp", None), "raw", None)
    sock = getattr(raw, "_sock", None)
    return sock if hasattr(sock, "settimeout") else None


def _qs(path: str, **params: Any) -> str:
    """Append ``limit`` / ``cursor`` (and any other query) when they are set."""
    pairs = []
    for k, v in params.items():
        if v is None or v == "":
            continue
        pairs.append((k, str(v)))
    if not pairs:
        return path
    return path + "?" + urllib.parse.urlencode(pairs)


def _metadata_filter(metadata: Mapping[str, str] | None) -> list[tuple[str, str]]:
    """``metadata[key]=value`` pairs. ⚠ The API compares text only, so a number would
    match nothing: refused here, or an empty list would read as "no such machine"."""
    pairs = []
    for k, v in (metadata or {}).items():
        if not isinstance(v, str):
            raise InvalidArgumentError(f"a metadata filter compares text: pass {k!r} as a string (got {v!r})")
        pairs.append((f"metadata[{k}]", v))
    return pairs


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follows redirects. Another host, port or scheme is another party and gets no
    ``Authorization`` header, as in ``fetch`` and curl.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(new.full_url) != _origin(req.full_url):
            new.remove_header("Authorization")
        return new


def _origin(url: str) -> "tuple[str, str | None, int | None]":
    p = urllib.parse.urlsplit(url)
    return p.scheme, p.hostname, p.port or {"https": 443, "http": 80}.get(p.scheme)


class Client:
    """Low-level API client. Most users want :class:`sistemo.Sandbox` instead.

    The API key is read from ``api_key=`` or the ``SISTEMO_API_KEY`` env var.
    The base URL is ``base_url=`` or ``SISTEMO_BASE_URL`` (default production).

    Retries (default max 3 attempts; a 429 is waited out after Retry-After for
    up to ``rate_limit_wait`` seconds without using them up) only when replaying cannot start a
    second side effect: GET/HEAD/OPTIONS/DELETE, or POST/PUT/PATCH with an
    ``Idempotency-Key``. Connection failures and HTTP 408/429/5xx follow
    that same rule. Exec without an idempotency key is **not** retried
    (would re-run the guest script).
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 120.0,
        *,
        max_retries: int = 2,
        retry_backoff: float = 0.4,
        retry_max_backoff: float = 8.0,
        rate_limit_wait: float = 120.0,
    ):
        self.api_key = api_key or os.environ.get("SISTEMO_API_KEY")
        if not self.api_key:
            raise SistemoError(
                "no API key — pass api_key= or set the SISTEMO_API_KEY environment variable"
            )
        self.base_url = (
            base_url or os.environ.get("SISTEMO_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.timeout = timeout
        self.max_retries = max(0, max_retries)
        self.retry_backoff = retry_backoff
        self.retry_max_backoff = retry_max_backoff
        #: How long a retry-safe call keeps waiting out 429s (after Retry-After)
        #: before raising RateLimitError. 429s do not use up ``max_retries``.
        self.rate_limit_wait = max(0.0, rate_limit_wait)
        self.last_request_id: str | None = None
        # One kept-alive connection per thread (http.client connections are not
        # thread-safe). Opening a fresh connection for every call cost ~0.2 s of
        # DNS + TCP + TLS each time through the edge; sb.run() makes 3+ calls.
        self._local = threading.local()
        self._ssl_context: ssl.SSLContext | None = None

    def close(self) -> None:
        """Close this thread's kept-alive connection. Safe to call repeatedly;
        the next request simply opens a new one."""
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        # Best effort: release this thread's socket when the client is dropped.
        try:
            self.close()
        except Exception:
            pass

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        headers: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        _raw: bytes | None = None,
        _want_raw: bool = False,
        _rate_limit_wait: float | None = None,
    ) -> Any:
        """HTTP JSON request with optional retries.

        Pass ``idempotency_key`` for create (and other POSTs you may safely
        retry). Pass ``max_retries=0`` to disable retries for one call (e.g. exec).
        A ``429`` is still waited out (``rate_limit_wait``): it means nothing was done.
        """
        retries = self.max_retries if max_retries is None else max(0, max_retries)
        method_u = method.upper()
        _check_idempotency_key(idempotency_key)
        hdrs = dict(headers or {})
        req_id = None
        for k, v in hdrs.items():
            if k.lower() == "x-request-id" and v:
                req_id = v
                break
        if not req_id:
            req_id = str(uuid.uuid4())
            hdrs["X-Request-Id"] = req_id
        self.last_request_id = req_id

        # ⚠ A 429 does not spend max_retries. It means "nothing was done, come
        # back after Retry-After", and a burst (10 creates at once against the
        # 1/s machine bucket) needs more than two tries to drain: three
        # attempts are not enough.
        # ⚠ And it is waited out on EVERY call, whatever the method, key or
        # max_retries: the API refused before doing anything, so sending the
        # same request again cannot do anything twice. Raising it from exec
        # starts, snapshots and secret binds made every caller write the same
        # retry loop, and under load most did not. A Retry-After beyond what is
        # left of rate_limit_wait (a daily transfer limit) raises at once.
        attempt = 0
        limited = 0
        limit_deadline: float | None = None
        while True:
            try:
                return self._once(
                    method_u, path, body, headers=hdrs, idempotency_key=idempotency_key,
                    raw_body=_raw, want_raw=_want_raw, resend=max_retries != 0,
                )
            except APIError as e:
                if e.status == 429:
                    now = time.monotonic()
                    if limit_deadline is None:
                        # A caller with its own deadline (close()) passes 0 and waits itself.
                        wait = self.rate_limit_wait if _rate_limit_wait is None else _rate_limit_wait
                        limit_deadline = now + wait
                    delay = retry_delay(
                        min(limited, 4), self.retry_backoff, self.retry_max_backoff, e
                    )
                    asked = getattr(e, "_retry_after_full", None)
                    if now + max(delay, asked or 0.0) > limit_deadline:
                        raise
                    limited += 1
                    time.sleep(delay)
                    continue
                if retries == 0 or not self._should_retry_http(
                    method_u, e.status, idempotency_key
                ):
                    raise
                if attempt >= retries:
                    raise
                self._sleep(attempt, e)
                attempt += 1
            except SistemoError:
                # connection / timeout / invalid JSON. Same safety rule as
                # HTTP retries: a POST without Idempotency-Key must not replay.
                if attempt >= retries or not self._retry_safe(
                    method_u, idempotency_key
                ):
                    raise
                self._sleep(attempt, None)
                attempt += 1

    def _once(
        self,
        method: str,
        path: str,
        body: dict | None,
        *,
        headers: Mapping[str, str] | None,
        idempotency_key: str | None,
        raw_body: bytes | None = None,
        want_raw: bool = False,
        resend: bool = True,
    ) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else raw_body
        hdrs: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if data is not None:
            hdrs["Content-Type"] = "application/json" if body is not None else "application/octet-stream"
        if idempotency_key:
            hdrs["Idempotency-Key"] = idempotency_key
        if headers:
            hdrs.update(headers)
        # ⚠ The timeout bounds the WHOLE request, body included, as the JS
        # SDK's does. A per-socket-operation timeout never tripped against a
        # server that trickled its body a byte at a time: timeout=2 took 7.8 s
        # against one byte every 0.6 s.
        deadline = time.monotonic() + self.timeout
        try:
            status, resp_headers, raw = self._exchange(
                method, self.base_url + path, data, hdrs, deadline,
                # ⚠ resend is False for a call made with max_retries=0: a dropped
                # kept-alive connection is no reason to send that one twice either.
                replay_safe=resend and self._retry_safe(method, idempotency_key),
                # Only where the retry that follows is safe and will happen.
                first_byte=_ANSWER_STARTS_WITHIN if resend and method == "GET" and not want_raw else None,
            )
        except (socket.timeout, TimeoutError) as e:
            # ⚠ socket.timeout is only an alias of TimeoutError from Python 3.10;
            # on the 3.8/3.9 floor a read timeout raises it directly.
            raise SistemoError(f"connection error: timeout ({e})") from e
        except urllib.error.URLError as e:
            raise SistemoError(f"connection error: {e.reason}") from e
        except (http.client.HTTPException, OSError) as e:
            # RemoteDisconnected / IncompleteRead (HTTPException), refused,
            # reset, DNS failure, TLS failure (OSError): all connection-class.
            raise SistemoError(f"connection error: {e}") from e
        if status < 400:
            return (resp_headers, raw) if want_raw else _json_object(raw)
        detail, code, parsed = "request failed", None, None
        try:
            parsed = json.loads(raw)
            # Some errors use `error` rather than `detail` (an unconfirmed
            # exec start is the live example), so fall back rather than
            # reporting "request failed" over a message that was right there.
            detail = parsed.get("detail") or parsed.get("error") or detail
            code = parsed.get("code")
        except Exception:
            parsed = None
        # As sent (0.4.1): retry_delay caps each sleep at a minute itself.
        retry_after = parse_retry_after(resp_headers.get("Retry-After") if resp_headers else None, cap=None)
        request_id = None
        if isinstance(parsed, dict):
            request_id = parsed.get("request_id")
        if not request_id and resp_headers:
            request_id = resp_headers.get("X-Request-Id")
        if not request_id:
            request_id = self.last_request_id
        err = api_error(
            status,
            detail,
            code,
            parsed if isinstance(parsed, dict) else None,
            retry_after=retry_after,
            request_id=str(request_id) if request_id else None,
        )
        # Uncapped, so a 429 that asks for hours is not waited on for minutes.
        err._retry_after_full = parse_retry_after(
            resp_headers.get("Retry-After") if resp_headers else None, cap=None
        )
        raise err from None

    # --- transport -----------------------------------------------------------

    def _exchange(
        self,
        method: str,
        url: str,
        data: bytes | None,
        headers: dict[str, str],
        deadline: float,
        *,
        replay_safe: bool,
        first_byte: float | None = None,
    ) -> tuple[int, Any, bytes]:
        """Send one request and read the whole response: (status, headers, body).

        Uses this thread's kept-alive connection. Falls back to urllib (a new
        connection, as before 0.3.0) when a proxy applies to the URL — urllib
        honours HTTP(S)_PROXY / NO_PROXY and a raw connection would not — and
        when the server answers with a redirect, which urllib follows.

        Error bodies are returned, not raised: the caller turns status >= 400
        into an APIError. An error body that cannot be read becomes b"".
        """
        parts = urllib.parse.urlsplit(url)
        proxy = _proxy_for(parts)
        # A tunnel can be kept; anything else (an http:// API, another kind of
        # proxy) goes the old way, one connection per request.
        if proxy and not (parts.scheme == "https" and proxy.lower().startswith(("http://", "https://"))):
            return self._exchange_urllib(method, url, data, headers, deadline, first_byte)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        for attempt in (0, 1):
            # A call that must not be sent twice reuses only a connection used
            # in the last few seconds, so "the server had closed it" — which
            # would leave it unsent and unretryable — practically cannot happen.
            conn, reused = self._connection(
                parts, deadline if first_byte is None else min(deadline, time.monotonic() + first_byte),
                _KEEPALIVE_IDLE if replay_safe else _KEEPALIVE_IDLE_UNSAFE, proxy,
            )
            try:
                conn.request(method, target, body=data, headers=headers)
                resp = conn.getresponse()
            except (http.client.RemoteDisconnected, ConnectionResetError,
                    BrokenPipeError, ConnectionAbortedError):
                self.close()
                # A kept-alive connection the server had already closed fails
                # before any response; the request was never processed. Retry
                # once on a fresh connection — but only a call that is safe to
                # replay anyway, so a dropped exec start is never sent twice.
                if reused and attempt == 0 and replay_safe:
                    continue
                raise
            except BaseException:
                self.close()
                raise
            if resp.status in (301, 302, 303, 307, 308):
                self.close()
                return self._exchange_urllib(method, url, data, headers, deadline, first_byte)
            try:
                raw = _read_by(resp, deadline)
            except BaseException:
                self.close()
                if resp.status >= 400:
                    return resp.status, resp.headers, b""
                raise
            if resp.will_close:
                self.close()
            else:
                self._local.last_used = time.monotonic()
            return resp.status, resp.headers, raw
        raise AssertionError("unreachable")  # pragma: no cover

    def _connection(
        self, parts: urllib.parse.SplitResult, deadline: float, max_idle: float, proxy: str | None
    ) -> tuple[Any, bool]:
        """This thread's connection to the API host, opened if needed.

        Returns (connection, reused). A connection idle longer than
        ``max_idle`` is replaced rather than risked: the edge closes idle
        connections, and a request written onto one it just closed fails.
        """
        key = (parts.scheme, parts.hostname, parts.port, proxy)
        conn = getattr(self._local, "conn", None)
        idle = time.monotonic() - getattr(self._local, "last_used", 0.0)
        if conn is not None and (getattr(self._local, "key", None) != key or idle > max_idle
                                 or conn.sock is None):
            self.close()
            conn = None
        remaining = max(0.001, deadline - time.monotonic())
        if conn is not None:
            conn.sock.settimeout(remaining)
            return conn, True
        if parts.scheme == "https":
            if self._ssl_context is None:
                self._ssl_context = ssl.create_default_context()
            via = urllib.parse.urlsplit(proxy) if proxy else parts
            conn = http.client.HTTPSConnection(
                via.hostname, via.port or (80 if proxy else None), timeout=remaining, context=self._ssl_context
            )
            if proxy:
                # CONNECT, then TLS with the API itself: the proxy sees neither
                # the key nor the request. As urllib does, the proxy is spoken to
                # in plain HTTP whatever its URL says.
                auth = {}
                if via.username is not None:
                    cred = f"{urllib.parse.unquote(via.username)}:{urllib.parse.unquote(via.password or '')}"
                    auth["Proxy-Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
                conn.set_tunnel(parts.hostname, parts.port or 443, headers=auth)
        elif parts.scheme == "http":
            conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=remaining)
        else:
            raise SistemoError(f"unsupported URL scheme: {parts.scheme!r}")
        self._local.conn, self._local.key = conn, key
        return conn, False

    def _exchange_urllib(
        self, method: str, url: str, data: bytes | None, headers: dict[str, str], deadline: float,
        first_byte: float | None = None,
    ) -> tuple[int, Any, bytes]:
        """The pre-0.3.0 transport: one new connection per request via urllib."""
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        remaining = max(0.001, deadline - time.monotonic())
        if first_byte is not None:
            remaining = min(remaining, first_byte)  # _read_by then gives the body the rest
        try:
            with urllib.request.build_opener(_Redirects).open(req, timeout=remaining) as resp:
                return resp.status, resp.headers, _read_by(resp, deadline)
        except urllib.error.HTTPError as e:
            # ⚠ e.read() can IncompleteRead the same way resp.read() can.
            try:
                raw = _read_by(e, deadline)
            except (http.client.HTTPException, OSError):
                raw = b""
            return e.code, e.headers, raw

    def _retry_safe(self, method: str, idempotency_key: str | None) -> bool:
        """Whether replaying this call cannot start a second side effect.

        ⚠ POST /execs has no Idempotency-Key. A dropped connection after the
        guest accepted the start would re-run the script if we retried. The
        caller-minted exec_id makes a replay a 409, which is safe — and still
        contradicts "exec starts are never retried". GET/HEAD/OPTIONS/DELETE
        and POSTs that opted into idempotency may retry. So may PUT: its one use
        is a file part, which the API never writes twice.
        """
        if method in ("GET", "HEAD", "OPTIONS", "DELETE", "PUT"):
            return True
        return bool(idempotency_key)

    def _should_retry_http(
        self, method: str, status: int, idempotency_key: str | None
    ) -> bool:
        if status not in _RETRY_STATUSES:
            return False
        return self._retry_safe(method, idempotency_key)

    def _sleep(self, attempt: int, err: APIError | None) -> None:
        time.sleep(
            retry_delay(attempt, self.retry_backoff, self.retry_max_backoff, err)
        )

    # --- volumes (incl. detachable root volumes) ---------------------------

    def list_volumes(
        self, *, cursor: str | None = None, limit: int | None = None
    ) -> Page:
        """List the account's volumes (root and data).

        Returns a :class:`Page`. Index it like a list; ``next_cursor`` is
        ``None`` on the last page. Walk every page with :meth:`iter_volumes`.
        """
        # API may return "volumes": null when empty — never hand back None.
        out = self.request("GET", _qs("/v1/volumes", cursor=cursor, limit=limit))
        return Page(out.get("volumes") or [], out.get("next_cursor"))

    def iter_volumes(self, *, limit: int | None = None) -> Iterator[dict]:
        """Yield every volume, following ``next_cursor`` until the last page."""
        yield from self._iter_pages(self.list_volumes, limit=limit)

    def list_machines(
        self,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        state: str | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> Page:
        """List the account's machines. Same paging contract as :meth:`list_volumes`.

        ``state="running"`` keeps the machines in that state. ``metadata={"job": "42"}``
        keeps those created with all of these values, compared as text (up to 10).
        """
        filters = _metadata_filter(metadata)
        path = _qs("/v1/machines", cursor=cursor, limit=limit, state=state)
        if filters:
            path += ("&" if "?" in path else "?") + urllib.parse.urlencode(filters)
        out = self.request("GET", path)
        return Page(out.get("machines") or [], out.get("next_cursor"))

    def get_machine(self, machine_id: str) -> dict:
        """One machine (``GET /v1/machines/{id}``), as :meth:`list_machines` returns it.

        To work with it, use ``Sandbox.connect(machine_id)`` instead.
        """
        return self.request("GET", f"/v1/machines/{_seg(machine_id)}")

    def iter_machines(
        self,
        *,
        limit: int | None = None,
        state: str | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> Iterator[dict]:
        """Yield every machine, following ``next_cursor`` until the last page.
        ``state`` and ``metadata`` filter as in :meth:`list_machines`."""
        yield from self._iter_pages(
            partial(self.list_machines, state=state, metadata=metadata), limit=limit
        )

    def _iter_pages(self, fetch, *, limit: int | None = None) -> Iterator[dict]:
        cursor = None
        while True:
            page = fetch(cursor=cursor, limit=limit)
            yield from page
            nxt = page.next_cursor
            # Stop on last page, and if a cursor ever repeats — that is a
            # broken page, not a reason to loop forever.
            if not nxt or nxt == cursor:
                return
            cursor = nxt

    def create_volume(self, name: str, size_gb: int) -> dict:
        """Create a standalone data volume."""
        return self.request(
            "POST",
            "/v1/volumes",
            {"name": name, "size_gb": size_gb},
            idempotency_key=str(uuid.uuid4()),
        )

    def attach_volume(self, machine_id: str, volume_id: str) -> dict:
        """Attach a volume (root or data) to a STOPPED machine."""
        return self.request(
            "POST",
            f"/v1/machines/{_seg(machine_id)}/volume/attach",
            {"volume_id": volume_id},
            idempotency_key=str(uuid.uuid4()),
        )

    def detach_volume(self, machine_id: str, volume_id: str) -> dict:
        """Detach a volume from a STOPPED machine. A detached root volume's disk
        is preserved and can be re-attached or booted onto a new sandbox."""
        return self.request(
            "POST",
            f"/v1/machines/{_seg(machine_id)}/volume/detach",
            {"volume_id": volume_id},
            idempotency_key=str(uuid.uuid4()),
        )

    def delete_volume(self, volume_id: str) -> dict:
        """Delete a detached volume."""
        return self.request("DELETE", f"/v1/volumes/{_seg(volume_id)}")

    def list_secrets(self) -> list:
        """The account's secrets — names, custody, hosts and how many machines
        each is bound to (``GET /v1/secrets``). Never a value: values are
        write-only, and secrets are created in the dashboard."""
        rec = self.request("GET", "/v1/secrets")
        return list((rec or {}).get("secrets") or [])

    def get_quotas(self) -> dict:
        """Account limits and current usage (``GET /v1/quotas``).

        The body is returned as the API sent it (``tier``, ``quotas``,
        ``per_machine``). Unknown fields are kept.
        """
        return self.request("GET", "/v1/quotas")

    def list_images(self) -> list:
        """The image catalog (``GET /v1/images``).

        Each item is one catalog image. Pass its ``name`` as ``stack`` when
        creating a sandbox. An empty catalog is ``[]``, never ``None``.
        """
        out = self.request("GET", "/v1/images")
        return list(out.get("images") or [])

    def list_snapshots(
        self, *, cursor: str | None = None, limit: int | None = None
    ) -> Page:
        """List the account's snapshots. Same paging contract as :meth:`list_volumes`."""
        out = self.request("GET", _qs("/v1/snapshots", cursor=cursor, limit=limit))
        return Page(out.get("snapshots") or [], out.get("next_cursor"))

    def get_snapshot(self, snapshot_id: str) -> dict:
        """One snapshot (``GET /v1/snapshots/{id}``), as :meth:`list_snapshots` returns it."""
        return self.request("GET", f"/v1/snapshots/{_seg(snapshot_id)}")

    def iter_snapshots(self, *, limit: int | None = None) -> Iterator[dict]:
        """Yield every snapshot, following ``next_cursor`` until the last page."""
        yield from self._iter_pages(self.list_snapshots, limit=limit)

    def restore_snapshot(self, snapshot_id: str) -> dict:
        """Roll a volume back to this snapshot (``POST /v1/snapshots/{id}/restore``)."""
        return self.request("POST", f"/v1/snapshots/{_seg(snapshot_id)}/restore")

    def delete_snapshot(self, snapshot_id: str) -> dict:
        """Delete a snapshot (``DELETE /v1/snapshots/{id}``)."""
        return self.request("DELETE", f"/v1/snapshots/{_seg(snapshot_id)}")


# The API refuses an Idempotency-Key over 255 printable ASCII characters. A
# longer one never even reaches it: proxies answer an HTML 400 from 8 KiB and a
# CDN 520 from ~16 KiB — a 5xx this client would RETRY although it can never
# succeed. So it is refused here, before anything is sent.
MAX_IDEMPOTENCY_KEY_LEN = 255


def _check_idempotency_key(key: str | None) -> None:
    if key is None:
        return
    # ⚠ "" used to pass this check and then be dropped (the header is only sent
    # for a non-empty key), so a caller who meant to make a create retry-safe
    # silently was not. The JS SDK already refused it.
    if len(key) == 0 or len(key) > MAX_IDEMPOTENCY_KEY_LEN or not all(0x21 <= ord(c) <= 0x7E for c in key):
        raise InvalidArgumentError(
            f"idempotency_key must be 1-{MAX_IDEMPOTENCY_KEY_LEN} printable ASCII characters "
            f"with no spaces (got {len(key)}) — a UUID is ideal"
        )
