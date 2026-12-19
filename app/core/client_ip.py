# app/core/client_ip.py
"""Identify the calling client, for limits that are keyed on who is calling.

Every per-caller limit keys on this value: the global per-IP rate limit, the
x402 free-tier rate limit, the daily spend budget (#102), the pool's per-address
allowance, the chunk free-tier byte quota, and the top-caller tracker (the list
in CLAUDE.md, "Caller identity"). A caller who can change the value at will is
not limited by any of them.

## Why the previous approach was a trap rather than a bug

There were two near-identical copies of this function, in `app/x402/middleware.py`
and `app/middleware/rate_limit.py`. Both took the FIRST entry of
`X-Forwarded-For` and trusted it:

    return forwarded_for.split(",")[0].strip()

`X-Forwarded-For` is a list, appended to by each proxy it passes through, so the
leftmost entry is the one FURTHEST from us — and if any proxy appends rather than
replaces, that entry is whatever the client sent. A caller rotating the header
would then get a fresh rate-limit window and a fresh spend budget on every
request. That is the same failure the pool allowance had when every distinct
`Origin` minted a new budget.

It was not exploitable: Caddy is configured to replace the header rather than
append, verified on 2026-09-09 by exhausting the free-tier limit and retrying
with three different forged values — all still refused. But the safety lived
entirely in the proxy's configuration, nothing in this repository recorded the
dependency, and no test pinned it. Setting `trusted_proxies` in Caddy, putting a
CDN in front, or moving to a load balancer that appends would have made all three
controls bypassable with nothing failing to say so.

## What this does instead

Count back from the RIGHT by the number of proxies we actually have in front of
us. The rightmost entry is the one our own proxy added and is therefore the only
entry we know to be truthful; each further step left is one hop further out.

With `TRUSTED_PROXY_HOPS = 1` this is correct whether the proxy replaces or
appends, which is the property worth having — it stops depending on a behaviour
nobody here controls:

    header "1.2.3.4"                    (Caddy replaced)  -> 1.2.3.4
    header "9.9.9.9, 1.2.3.4"           (Caddy appended)  -> 1.2.3.4
    header "9.9.9.9, 8.8.8.8, 1.2.3.4"  (forged chain)    -> 1.2.3.4

A forged chain cannot reach past the hop count, because entries to the right of
the client are added by infrastructure we control.

## Only addresses become keys (#697)

Without a proxy in front, the header is whatever the caller sent. Two forms
got past limits: `X-Real-IP`, read whenever `X-Forwarded-For` was absent,
passed every limit (a fresh key per request); the literal value "unknown"
passed the x402 free-tier limit, which skipped it (the global limit, spend
budget and pool already treated it as one caller). Now X-Real-IP is not read, every
X-Forwarded-For entry we rely on must parse as an IP address or the direct peer
is used, and "unknown" (no peer at all) is limited as one shared caller.

## Only our proxy may forward (#723)

Counting from the right protects against a caller who goes through the proxy.
It did not protect against one who reaches the gateway directly: the header
was read from any connection peer, so with `TRUSTED_PROXY_HOPS = 1` a direct
caller sending a different valid address on every request got a fresh key
each time. Now the header is read only when the direct peer is in
`TRUSTED_PROXY_CIDRS` (loopback and the private ranges by default, `*` for any
peer); from any other peer it is ignored and the peer is the caller. Such a
request is logged once per peer (up to 256 peers), without the header value,
so a list that leaves out the real proxy shows up in the logs instead of
silently putting every caller behind it into one bucket. On the hosted deployment
the peer was checked to be the Docker bridge gateway, inside the default list.

## The scheme, under the same rule (#721)

With uvicorn's proxy headers off, the ASGI scheme behind the TLS proxy is
`http`, so trailing-slash redirects pointed to `http://`. `forwarded_proto()`
reads X-Forwarded-Proto only where X-Forwarded-For would be read, and
`ForwardedProtoMiddleware` and x402's `public_url()` both use it.
"""
import ipaddress
import logging
from functools import lru_cache
from typing import Optional

from fastapi import Request
from starlette.requests import HTTPConnection

from app.core.config import TRUST_ANY_PEER, parse_trusted_proxy_cidrs, settings

logger = logging.getLogger(__name__)

UNKNOWN = "unknown"

# Peers already warned about for sending X-Forwarded-For from outside
# TRUSTED_PROXY_CIDRS (#723), so each is logged once. Bounded: past the cap one
# last line says so and nothing more is logged or remembered.
_UNTRUSTED_PEER_WARN_CAP = 256
_warned_untrusted_peers: set = set()
_warned_cap_reached = False


def _peer(request: Request) -> str:
    """The direct TCP peer — never forgeable, but it is the proxy when behind one.

    Not forgeable only because uvicorn's own proxy-header handling is off
    (`--no-proxy-headers` in the Dockerfile, `proxy_headers=False` in run.py).
    With it on, uvicorn replaces the peer with the X-Forwarded-For value,
    unchecked, before this code runs, whenever the peer is in
    FORWARDED_ALLOW_IPS (loopback by default) (#697).

    Used as it is, address or not (a test client's peer is "testclient"). The
    UNKNOWN key exists only for a connection with no peer at all, and every
    limit keyed on the caller limits it as one shared caller (#697).
    """
    if request.client and request.client.host:
        return request.client.host
    return UNKNOWN


@lru_cache(maxsize=8)
def _trusted_networks(value: str):
    """The parsed setting, cached per value (startup already validated it)."""
    return parse_trusted_proxy_cidrs(value)


def _peer_is_trusted(request: HTTPConnection) -> bool:
    """Whether the direct peer may tell us who the caller is (#723).

    True for any peer, or none, when TRUSTED_PROXY_CIDRS is `*`. Otherwise the
    peer must be an IP address inside one of the listed networks; an
    IPv4-mapped IPv6 peer is checked as its IPv4 address. A peer that is not
    an address (a test client's "testclient"), one with a zone id, or no peer
    at all is not trusted.
    """
    trusted = _trusted_networks(settings.TRUSTED_PROXY_CIDRS)
    if trusted == TRUST_ANY_PEER:
        return True
    host = request.client.host if request.client else None
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if getattr(addr, "scope_id", None) is not None:
        return False
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr.version == net.version and addr in net for net in trusted)


def _warn_untrusted_peer(peer: str) -> None:
    """Log, once per peer, that its X-Forwarded-For was ignored (#723).

    Makes a wrong TRUSTED_PROXY_CIDRS visible: if the real proxy is outside the
    list, every caller behind it shares the proxy's key. The header value is
    never logged; the peer is cut to 64 characters and repr-escaped.
    """
    global _warned_cap_reached
    if peer in _warned_untrusted_peers or _warned_cap_reached:
        return
    if len(_warned_untrusted_peers) >= _UNTRUSTED_PEER_WARN_CAP:
        _warned_cap_reached = True
        logger.warning(
            "%d peers outside TRUSTED_PROXY_CIDRS sent X-Forwarded-For; further "
            "peers will not be logged.", _UNTRUSTED_PEER_WARN_CAP,
        )
        return
    _warned_untrusted_peers.add(peer)
    logger.warning(
        "Ignoring X-Forwarded-For from peer %r, which is outside "
        "TRUSTED_PROXY_CIDRS; the peer is used as the caller. If this peer is "
        "your reverse proxy, add its network to TRUSTED_PROXY_CIDRS, or every "
        "caller behind it shares one limit.",
        peer[:64],
    )


def _valid_ip(value: str) -> Optional[str]:
    """The value as a normalised IP address, or None if it is not one.

    Header entries are caller-written text. Anything that is not a plain
    address — "unknown", an obfuscated identifier, an address with a port, an
    IPv6 address with a zone id, garbage — must not become a limit key, or every
    distinct string is a fresh budget (#697).
    """
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    # An IPv6 zone id ("fe80::1%eth0") is free text of any length that would
    # otherwise reach logs and audit records; a client address never has one.
    if getattr(addr, "scope_id", None) is not None:
        return None
    return str(addr)


def _forwarded_for(headers) -> str:
    """Every X-Forwarded-For line, joined as one list (RFC 9110 5.3).

    Reading only the first line would let a caller's own line win over the one
    a proxy adds as a separate field.
    """
    getlist = getattr(headers, "getlist", None)
    if getlist is not None:
        return ",".join(getlist("X-Forwarded-For"))
    return headers.get("X-Forwarded-For") or ""


def forwarded_proto(conn: HTTPConnection) -> Optional[str]:
    """The scheme the caller used, as the trusted proxy reports it (#721).

    `http` or `https` from X-Forwarded-Proto, or None to keep the connection's
    own scheme. Read under the same rule as X-Forwarded-For: only when
    TRUSTED_PROXY_HOPS is above 0 and the direct peer is in
    TRUSTED_PROXY_CIDRS (#723); from anyone else the header is the caller's own
    text. Header lines are joined and the rightmost entry is used, the one our
    proxy wrote; any other value than http or https (case-insensitive) is
    ignored. Shared by `ForwardedProtoMiddleware` and x402's `public_url()`.
    """
    if settings.TRUSTED_PROXY_HOPS <= 0 or not _peer_is_trusted(conn):
        return None
    getlist = getattr(conn.headers, "getlist", None)
    if getlist is not None:
        value = ",".join(getlist("X-Forwarded-Proto"))
    else:
        value = conn.headers.get("X-Forwarded-Proto") or ""
    proto = value.split(",")[-1].strip().lower()
    return proto if proto in ("http", "https") else None


def get_client_ip(request: Request) -> str:
    """The calling client's address, as far as the proxy configuration allows.

    Reads `TRUSTED_PROXY_HOPS`: the number of proxies between the internet and
    the application. 0 means the application is directly exposed, in which case
    forwarding headers are ignored entirely rather than half-trusted. Above 0,
    the header is still ignored unless the direct peer is in
    `TRUSTED_PROXY_CIDRS` (#723).

    Only X-Forwarded-For is read. X-Real-IP is not (#697): the hosted proxy does
    not set it, and when X-Forwarded-For was absent it handed the caller a key
    of their own choosing.
    """
    hops = settings.TRUSTED_PROXY_HOPS

    # Directly exposed: the headers carry no authority at all, so reading them
    # would be strictly worse than using the connection we actually have.
    if hops <= 0:
        return _peer(request)

    # Only a listed peer (our proxy) may speak for the caller. Anyone else
    # could otherwise reach the gateway directly and send a different valid
    # address on every request, a fresh key each time (#723).
    if not _peer_is_trusted(request):
        if _forwarded_for(request.headers).strip():
            _warn_untrusted_peer(_peer(request))
        return _peer(request)

    parts = [p.strip() for p in _forwarded_for(request.headers).split(",") if p.strip()]
    if parts:
        index = len(parts) - hops
        if index >= 0:
            # The chosen entry and everything to its right were written by
            # proxies we run, so all of them must be addresses. One that is not
            # means the header is not what the deployment produces; the peer
            # is the safe answer, as for a short chain below (#697).
            trusted = [_valid_ip(p) for p in parts[index:]]
            if all(trusted):
                return trusted[0]
            logger.warning(
                "X-Forwarded-For entry %r is not an IP address; using the "
                "direct peer instead.",
                parts[index:][trusted.index(None)][:64],
            )
            return _peer(request)
        # Fewer entries than configured hops: the header disagrees with the
        # deployment. Falling back to the peer is the safe direction — it may
        # group callers together behind a proxy, which over-limits, rather
        # than trusting a value that is short by a hop, which under-limits.
        logger.warning(
            "X-Forwarded-For has %d entries but TRUSTED_PROXY_HOPS is %d; "
            "using the direct peer instead. Check the setting against the "
            "actual number of proxies.",
            len(parts), hops,
        )
        return _peer(request)

    return _peer(request)


def client_key(ip: str) -> str:
    """The key per-caller limits use for an address (#367).

    IPv6 clients are normally given a whole /64, so keying on the full address
    lets one client present billions of fresh ones. IPv6 addresses are grouped
    by their /64; IPv4 addresses are used as they are.
    """
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def get_client_key(request: Request) -> str:
    """get_client_ip() grouped for per-caller limits (see client_key)."""
    return client_key(get_client_ip(request))
