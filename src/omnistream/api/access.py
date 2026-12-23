"""Who may control OmniStream, and which web pages may talk to it.

OmniStream can play any audio file on the computer it runs on, and can capture
everything that computer is playing. Those controls belong to the person using
that computer. Everyone else only needs to join a room and listen.

Two rules follow from that:

* Creating rooms and choosing what plays is only for the host: someone using
  OmniStream's own page on the computer that runs it (see :func:`is_host`).
* Other websites can't use a visitor's browser to reach the server. Without
  this, any page the host happened to open could start a capture and listen
  (see :class:`LocalPagesOnly`).
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from starlette.requests import HTTPConnection
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose

from omnistream.config import settings

HOST_ONLY = (
    "Only the computer running OmniStream can do this. "
    "Open http://localhost:{port} on that computer."
)

# Nobody can register these on the public internet, so a website can't use one
# to pass itself off as this server.
_PRIVATE_SUFFIXES = (".local", ".localhost", ".lan", ".home", ".home.arpa", ".internal")

# Added by proxies (Cloudflare Tunnel included) when they pass a request on.
# Such a request reaches us from this computer but was made somewhere else.
_FORWARDED_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip", "forwarded")


class ApiError(Exception):
    """An error to show the user, returned as ``{"error": message}``."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _parse_ip(text: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        ip = ipaddress.ip_address(text or "")
    except ValueError:
        return None
    # A socket that serves both IPv4 and IPv6 reports 10.0.0.5 as ::ffff:10.0.0.5.
    return getattr(ip, "ipv4_mapped", None) or ip


def _hostname(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return ""


def _is_named_as_ours(hostname: str) -> bool:
    """True for names only this server or its own network would use."""
    return bool(hostname) and (
        "." not in hostname  # a bare computer name
        or hostname.endswith(_PRIVATE_SUFFIXES)
        or hostname in settings.allowed_hosts.lower().replace(",", " ").split()
        or hostname == _hostname(settings.public_url or "")
    )


def _is_same_origin(conn: HTTPConnection) -> bool:
    """True if the request came from our own page (or not from a page at all)."""
    origin = conn.headers.get("origin")
    if origin is None:
        return True
    return urlsplit(origin).netloc.lower() == conn.headers.get("host", "").lower()


def refusal(conn: HTTPConnection) -> str | None:
    """Why this request must not be served, or None if it's fine."""
    # The name the visitor typed. A website that points its own domain at this
    # computer (DNS rebinding) shows up here under that domain.
    host = _hostname(f"//{conn.headers.get('host', '')}")
    if not host:
        return "The request doesn't say which address it was sent to (no Host header)."
    if _parse_ip(host) is None and not _is_named_as_ours(host):
        return (
            f"OmniStream isn't set up to be opened as {host}.\n"
            f"If that name is yours, set OMNI_ALLOWED_HOSTS={host} and restart OmniStream."
        )
    # The page that made the request. Another OmniStream page on the network is
    # fine ("Connect to a server address instead"); a website isn't.
    if not _is_same_origin(conn):
        origin = _hostname(conn.headers["origin"])
        ip = _parse_ip(origin)
        if not (ip.is_private if ip else _is_named_as_ours(origin)):
            return "OmniStream can't be used from another website."
    return None


def is_host(conn: HTTPConnection) -> bool:
    """True if this request was made by the person running OmniStream."""
    if not _is_same_origin(conn):
        return False
    through_tunnel = "cf-connecting-ip" in conn.headers or (
        settings.public_url is not None
        and _hostname(f"//{conn.headers.get('host', '')}") == _hostname(settings.public_url)
    )
    if through_tunnel:
        return False  # "anyone on the network" never means the whole internet
    if settings.anyone_can_host:
        return True
    if any(header in conn.headers for header in _FORWARDED_HEADERS):
        return False
    client = _parse_ip(conn.client.host if conn.client else None)
    # Opening http://<this computer's own address> also counts: then both ends of
    # the connection have the same address, which no other device can have.
    server = _parse_ip((conn.scope.get("server") or ("",))[0])
    return client is not None and (client.is_loopback or client == server)


async def require_host(conn: HTTPConnection) -> None:
    """Dependency for endpoints that control this computer."""
    if not is_host(conn):
        raise ApiError(403, HOST_ONLY.format(port=settings.port))


class LocalPagesOnly:
    """Refuse requests that a website sends through a visitor's browser."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        reason = refusal(HTTPConnection(scope)) if scope["type"] in ("http", "websocket") else None
        if reason is None:
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await WebSocketClose(code=1008, reason=reason)(scope, receive, send)
        else:
            await PlainTextResponse(reason, status_code=403)(scope, receive, send)
