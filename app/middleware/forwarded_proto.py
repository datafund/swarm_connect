"""Take the request scheme from the trusted proxy's X-Forwarded-Proto (#721).

uvicorn runs with its proxy-header handling off (#697), so behind the TLS proxy
the ASGI scheme is `http`. Starlette builds the trailing-slash 307 Location from
that scheme, so `POST /api/v1/chunks` was redirected to `http://.../chunks/`
(measured on production) and a client following it resent its body in clear.

This sets `scope["scheme"]` from `client_ip.forwarded_proto()`: only when
TRUSTED_PROXY_HOPS is above 0 and the direct peer is in TRUSTED_PROXY_CIDRS,
the same rule as X-Forwarded-For (#723) and x402's `public_url()`. A WebSocket
scope gets `ws`/`wss`. The client address is left alone; `client_ip` keeps
interpreting X-Forwarded-For by its own rules. Installed outermost in
app.main, so every middleware and the router see the corrected scheme.
"""
from starlette.requests import HTTPConnection

from app.core.client_ip import forwarded_proto

_WEBSOCKET_SCHEME = {"http": "ws", "https": "wss"}


class ForwardedProtoMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            proto = forwarded_proto(HTTPConnection(scope))
            if proto is not None:
                if scope["type"] == "websocket":
                    proto = _WEBSOCKET_SCHEME[proto]
                scope = {**scope, "scheme": proto}
        await self.app(scope, receive, send)
