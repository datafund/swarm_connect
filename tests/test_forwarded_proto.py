"""Trailing-slash redirects keep the caller's scheme behind the proxy (#721).

uvicorn runs with --no-proxy-headers (#697), so the ASGI scheme behind the TLS
proxy is `http`, and Starlette builds the trailing-slash 307 Location from it.
Measured on production: `POST /api/v1/chunks` answered 307 with
`Location: http://<host>/api/v1/chunks/`, so a client following it resent its
body over plain HTTP. The gateway now takes the scheme from X-Forwarded-Proto
itself, under the same trust rule as X-Forwarded-For (#723).
"""
import pytest
from fastapi.testclient import TestClient

from app.core.config import DEFAULT_TRUSTED_PROXY_CIDRS, settings
from app.middleware.forwarded_proto import ForwardedProtoMiddleware

HOST = "gateway.example"
PROXY = ("127.0.0.1", 50000)        # inside the default TRUSTED_PROXY_CIDRS
OUTSIDER = ("203.0.113.9", 50000)   # outside every default range


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", DEFAULT_TRUSTED_PROXY_CIDRS)


def _client(peer):
    from app.main import app
    return TestClient(app, base_url=f"http://{HOST}", client=peer)


def _redirect(peer, path, headers):
    r = _client(peer).post(path, content=b"x", headers=headers, follow_redirects=False)
    assert r.status_code == 307, (r.status_code, r.text[:200])
    return r.headers["location"]


@pytest.mark.parametrize("path", ["/api/v1/chunks", "/api/v1/stamps"])
class TestTrailingSlashRedirect:
    def test_behind_a_trusted_proxy_it_points_to_https(self, path):
        assert _redirect(PROXY, path, {"X-Forwarded-Proto": "https"}) == f"https://{HOST}{path}/"

    def test_without_the_header_the_scheme_is_unchanged(self, path):
        assert _redirect(PROXY, path, {}) == f"http://{HOST}{path}/"

    def test_a_spoofed_header_from_an_untrusted_peer_is_ignored(self, path):
        assert _redirect(OUTSIDER, path, {"X-Forwarded-Proto": "https"}) == f"http://{HOST}{path}/"

    def test_with_no_proxy_configured_the_header_is_ignored(self, path, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 0)
        assert _redirect(PROXY, path, {"X-Forwarded-Proto": "https"}) == f"http://{HOST}{path}/"

    def test_any_peer_is_trusted_with_star(self, path, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXY_CIDRS", "*")
        assert _redirect(OUTSIDER, path, {"X-Forwarded-Proto": "https"}) == f"https://{HOST}{path}/"


class TestHeaderValues:
    @pytest.mark.parametrize("value,scheme", [
        ("HTTPS", "https"),
        (" https ", "https"),
        ("http", "http"),
        ("javascript", "http"),
        ("", "http"),
        ("https, http", "http"),     # the rightmost entry is the one our proxy wrote
        ("http, https", "https"),
        ("ftp, https", "https"),
        ("https, ftp", "http"),
    ])
    def test_value(self, value, scheme):
        assert _redirect(PROXY, "/api/v1/chunks", {"X-Forwarded-Proto": value}).startswith(f"{scheme}://")

    def test_a_second_header_line_counts_as_the_rightmost_entry(self):
        r = _client(PROXY).post(
            "/api/v1/chunks", content=b"x", follow_redirects=False,
            headers=[("X-Forwarded-Proto", "http"), ("X-Forwarded-Proto", "https")])
        assert r.status_code == 307
        assert r.headers["location"].startswith("https://")


async def _scheme_seen(scope, headers):
    seen = {}

    async def inner(scope, receive, send):
        seen["scheme"] = scope.get("scheme")

    scope = {"headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()], **scope}
    await ForwardedProtoMiddleware(inner)(scope, None, None)
    return seen["scheme"]


class TestTheMiddleware:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("proto,scheme", [("https", "wss"), ("http", "ws"), ("bogus", "ws")])
    async def test_websocket_scheme(self, proto, scheme):
        scope = {"type": "websocket", "scheme": "ws", "path": "/", "client": PROXY}
        assert await _scheme_seen(scope, {"X-Forwarded-Proto": proto}) == scheme

    @pytest.mark.asyncio
    async def test_websocket_from_an_untrusted_peer_is_unchanged(self):
        scope = {"type": "websocket", "scheme": "ws", "path": "/", "client": OUTSIDER}
        assert await _scheme_seen(scope, {"X-Forwarded-Proto": "https"}) == "ws"

    @pytest.mark.asyncio
    async def test_lifespan_passes_through_untouched(self):
        seen = {}

        async def inner(scope, receive, send):
            seen["scope"] = scope

        scope = {"type": "lifespan"}
        await ForwardedProtoMiddleware(inner)(scope, None, None)
        assert seen["scope"] is scope

    def test_it_wraps_every_gateway_middleware(self):
        """Every gateway middleware (x402's resource URL, client metrics, CORS)
        and the router's redirect see the corrected scheme. Only the Prometheus
        instrumentator, added later and blind to the scheme, is outside it."""
        from app.main import app
        names = [m.cls.__name__ for m in app.user_middleware]
        outside = names[:names.index("ForwardedProtoMiddleware")]
        assert set(outside) <= {"PrometheusInstrumentatorMiddleware"}, names
