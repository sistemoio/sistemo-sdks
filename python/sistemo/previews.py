"""Preview links to a port of a running sandbox — ``sb.preview()``, ``sb.previews``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Iterable, List, Optional, Union

from ._client import Page, _seg
from .errors import InvalidArgumentError

if TYPE_CHECKING:  # pragma: no cover
    from .sandbox import Sandbox


def _time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


@dataclass(frozen=True)
class Preview:
    """A preview link: ``https://<port>-<id>.sistemo.run``.

    ``url`` and ``token`` are set only on the link :meth:`Sandbox.preview`
    returned — the API shows a token once, and never in a list. Open ``url`` in
    a browser (a new tab; the token is in the ``#fragment``, which is never sent
    to a server). Programs send ``token`` as the ``X-Sistemo-Preview-Token``
    header to ``https://<host>/``.
    """

    id: str
    port: int
    host: str
    public: bool
    state: str  # "active", "expired" or "revoked"
    expires_at: Optional[datetime]
    created_at: Optional[datetime]
    revoked_at: Optional[datetime] = None
    revoked_reason: Optional[str] = None  # "user", "machine_stopped", "abuse", "account"
    requests: int = 0
    bytes: int = 0
    url: Optional[str] = None
    token: Optional[str] = None
    warning: Optional[str] = None
    # Visitor addresses allowed, as networks; empty = any address.
    allow_cidrs: tuple = ()
    # "desktop_view" or "desktop_control" for a desktop link, else None.
    purpose: Optional[str] = None

    @classmethod
    def _from(cls, d: dict) -> "Preview":
        return cls(
            id=str(d.get("id", "")),
            port=int(d.get("port") or 0),
            host=str(d.get("host", "")),
            public=bool(d.get("public")),
            state=str(d.get("state", "")),
            expires_at=_time(d.get("expires_at")),
            created_at=_time(d.get("created_at")),
            revoked_at=_time(d.get("revoked_at")),
            revoked_reason=d.get("revoked_reason"),
            requests=int(d.get("requests") or 0),
            bytes=int(d.get("bytes") or 0),
            url=d.get("url"),
            token=d.get("token"),
            warning=d.get("warning"),
            allow_cidrs=tuple(str(c) for c in (d.get("allow_cidrs") or ())),
            purpose=d.get("purpose"),
        )

    def __repr__(self) -> str:
        # ⚠ Never the token or the URL that carries it: a repr ends up in logs.
        return f"Preview(id={self.id!r}, port={self.port}, host={self.host!r}, state={self.state!r}, public={self.public})"


def _check_port(port: Any) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise InvalidArgumentError(f"port must be an integer from 1 to 65535, got {port!r}")
    return port


def _check_cidrs(allow_cidrs: Optional[Iterable[str]]) -> List[str]:
    if allow_cidrs is None:
        return []
    # ⚠ A bare string is iterable too: "10.0.0.0/8" would become ten one-character
    # entries. Refuse it rather than guess.
    if isinstance(allow_cidrs, (str, bytes)):
        raise InvalidArgumentError("allow_cidrs must be a list of CIDRs or addresses, not a single string")
    out = list(allow_cidrs)
    if not all(isinstance(c, str) and c.strip() for c in out):
        raise InvalidArgumentError(f"allow_cidrs entries must be non-empty strings, got {out!r}")
    if len(out) > 20:
        raise InvalidArgumentError(f"allow_cidrs may hold at most 20 entries, got {len(out)}")
    return out


def create_preview(
    sb: "Sandbox",
    port: int,
    *,
    expires_in: int = 3600,
    public: bool = False,
    allow_cidrs: Optional[Iterable[str]] = None,
) -> Preview:
    _check_port(port)
    if isinstance(expires_in, bool) or not isinstance(expires_in, int) or not 60 <= expires_in <= 86400:
        raise InvalidArgumentError(f"expires_in must be 60 to 86400 seconds, got {expires_in!r}")
    cidrs = _check_cidrs(allow_cidrs)
    body: dict = {"port": port, "expires_in": expires_in, "public": bool(public)}
    # Sent only when given: the body without it is exactly the 0.4.0 one.
    if cidrs:
        body["allow_cidrs"] = cidrs
    # ⚠ No automatic retry: a create is not idempotent on the server, and a
    # retried one would make a second link (counting against the 20 a machine may
    # have) whose token nobody ever saw.
    rec = sb._client.request(
        "POST",
        f"/v1/machines/{_seg(sb.id)}/previews",
        body,
        max_retries=0,
    )
    return Preview._from(rec)


class Previews:
    """The preview links of one sandbox. Every link is revoked when it stops."""

    def __init__(self, sandbox: "Sandbox"):
        self._sb = sandbox

    def list(self, *, limit: Optional[int] = None, cursor: Optional[str] = None) -> Page:
        """The machine's links, newest first — active, expired and revoked.

        Never carries a token. One page; pass ``next_cursor`` back as ``cursor``.
        """
        q = []
        if limit is not None:
            q.append(f"limit={int(limit)}")
        if cursor:
            q.append(f"cursor={_seg(cursor)}")
        path = f"/v1/machines/{_seg(self._sb.id)}/previews" + ("?" + "&".join(q) if q else "")
        rec = self._sb._client.request("GET", path)
        items = rec.get("previews") or [] if isinstance(rec, dict) else []
        return Page([Preview._from(p) for p in items], rec.get("next_cursor") if isinstance(rec, dict) else None)

    def revoke(self, link: Union[str, Preview]) -> None:
        """Revoke one link (an id or a :class:`Preview`). It stops working within
        seconds, open connections included. Revoking it again succeeds."""
        pid = link.id if isinstance(link, Preview) else str(link)
        self._sb._client.request("DELETE", f"/v1/machines/{_seg(self._sb.id)}/previews/{_seg(pid)}")

    def revoke_all(self) -> None:
        """Revoke every link of this sandbox."""
        self._sb._client.request("DELETE", f"/v1/machines/{_seg(self._sb.id)}/previews")

    def __iter__(self):
        return iter(self.list())
