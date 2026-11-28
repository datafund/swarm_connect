"""
BodyLimitMiddleware stops reading a JSON body once it is over the limit (#696).

It used to call request.body(), which reads the whole body, and compare the
length afterwards. A JSON body with chunked transfer encoding (no
Content-Length, so the fast refusal does not apply) was buffered whatever its
size, on every JSON POST route.
"""
import json

from fastapi import FastAPI, Request

from app.core.config import settings
from app.main import app
from app.middleware.body_limit import BodyLimitMiddleware
from tests.asgi_body import CountingBody, call

PIECE = 65536
CHUNKED_JSON = {"Content-Type": "application/json", "Transfer-Encoding": "chunked"}


def _echo_app():
    echo = FastAPI()

    @echo.post("/echo")
    async def handler(request: Request):
        raw = await request.body()
        return {"length": len(raw), "parsed": json.loads(raw)}

    echo.add_middleware(BodyLimitMiddleware)
    return echo


def test_chunked_json_over_the_limit_is_refused_after_at_most_one_more_message():
    limit = settings.MAX_JSON_BODY_BYTES
    receive = CountingBody(20_000_000, PIECE)
    status, body = call(app, "/api/v1/stamps/", receive, CHUNKED_JSON)
    assert status == 413
    assert body["code"] == "BODY_TOO_LARGE"
    assert limit < receive.sent <= limit + PIECE


def test_content_length_over_the_limit_is_still_refused_unread():
    receive = CountingBody(20_000_000, PIECE, refuse=True)
    status, body = call(app, "/api/v1/stamps/", receive,
                        {"Content-Type": "application/json", "Content-Length": "20000000"})
    assert (status, body["code"], receive.calls) == (413, "BODY_TOO_LARGE", 0)


def _serve(data, piece):
    """A receive that serves `data` in `piece`-sized messages."""
    parts = [data[i:i + piece] for i in range(0, len(data), piece)] or [b""]
    state = {"i": 0}

    async def receive():
        i = state["i"]
        state["i"] += 1
        return {"type": "http.request", "body": parts[i], "more_body": i + 1 < len(parts)}

    return receive


def test_chunked_json_within_the_limit_reaches_the_route_unchanged():
    payload = json.dumps({"items": ["x" * 100] * 50}).encode()
    status, body = call(_echo_app(), "/echo", _serve(payload, 97), CHUNKED_JSON)
    assert status == 200
    assert body == {"length": len(payload), "parsed": json.loads(payload)}


def test_content_length_json_within_the_limit_reaches_the_route_unchanged():
    payload = json.dumps({"a": [1, 2, {"b": "c"}]}).encode()
    status, body = call(_echo_app(), "/echo", _serve(payload, len(payload)),
                        {"Content-Type": "application/json", "Content-Length": str(len(payload))})
    assert status == 200
    assert body == {"length": len(payload), "parsed": json.loads(payload)}


def test_body_exactly_at_the_limit_reaches_the_route(monkeypatch):
    monkeypatch.setattr(settings, "MAX_JSON_BODY_BYTES", 1000)
    payload = b'"' + b"x" * 998 + b'"'
    status, body = call(_echo_app(), "/echo", _serve(payload, 100), CHUNKED_JSON)
    assert status == 200
    assert body["length"] == 1000


def test_body_one_byte_over_the_limit_is_refused(monkeypatch):
    monkeypatch.setattr(settings, "MAX_JSON_BODY_BYTES", 1000)
    receive = CountingBody(1001, 1)
    status, body = call(_echo_app(), "/echo", receive, CHUNKED_JSON)
    assert (status, body["code"], receive.sent) == (413, "BODY_TOO_LARGE", 1001)


def test_depth_check_still_applies_to_a_chunked_body():
    depth = settings.MAX_JSON_DEPTH + 5
    deep = b"[" * depth + b"]" * depth
    status, body = call(_echo_app(), "/echo", _serve(deep, 7), CHUNKED_JSON)
    assert (status, body["code"]) == (400, "JSON_TOO_DEEP")


def test_chunked_body_with_no_content_type_is_capped():
    """FastAPI parses a body without a Content-Type as JSON, so it gets the
    same capped read as a JSON one (#354, #696)."""
    limit = settings.MAX_JSON_BODY_BYTES
    receive = CountingBody(20_000_000, PIECE)
    status, body = call(app, "/api/v1/stamps/", receive, {"Transfer-Encoding": "chunked"})
    assert status == 413
    assert body["code"] == "BODY_TOO_LARGE"
    assert limit < receive.sent <= limit + PIECE


# --- Every body is capped, not only JSON ones (#717) ---
#
# The middleware used to inspect a body only when its Content-Type said JSON or
# was missing. FastAPI reads the whole body of a non-form route whatever the
# Content-Type, so a chunked text/plain (or octet-stream, form, multipart ...)
# body to a JSON route was buffered in full before the 422. 30 concurrent 20 MB
# ones OOM-killed a 512 MB container in the #712 review.

import pytest  # noqa: E402


@pytest.mark.parametrize("content_type", [
    "text/plain",
    "application/octet-stream",
    "application/x-www-form-urlencoded",
    "application/x-tar",
    "multipart/form-data; boundary=x",
])
def test_chunked_non_json_body_over_the_limit_is_refused(content_type):
    limit = settings.MAX_JSON_BODY_BYTES
    receive = CountingBody(20_000_000, PIECE)
    status, body = call(app, "/api/v1/stamps/", receive,
                        {"Content-Type": content_type, "Transfer-Encoding": "chunked"})
    assert status == 413
    assert body["code"] == "BODY_TOO_LARGE"
    assert limit < receive.sent <= limit + PIECE


def test_chunked_text_body_over_the_limit_is_refused_on_patch():
    limit = settings.MAX_JSON_BODY_BYTES
    receive = CountingBody(20_000_000, PIECE)
    status, body = call(app, "/api/v1/stamps/" + "ab" * 32 + "/extend", receive,
                        {"Content-Type": "text/plain", "Transfer-Encoding": "chunked"},
                        method="PATCH")
    assert (status, body["code"]) == (413, "BODY_TOO_LARGE")
    assert limit < receive.sent <= limit + PIECE


def test_text_content_length_over_the_limit_is_refused_unread():
    receive = CountingBody(20_000_000, PIECE, refuse=True)
    status, body = call(app, "/api/v1/stamps/", receive,
                        {"Content-Type": "text/plain", "Content-Length": "20000000"})
    assert (status, body["code"], receive.calls) == (413, "BODY_TOO_LARGE", 0)


def _any_method_echo_app():
    echo = FastAPI()

    @echo.api_route("/echo", methods=["POST", "DELETE"])
    async def handler(request: Request):
        return {"length": len(await request.body())}

    echo.add_middleware(BodyLimitMiddleware)
    return echo


def test_delete_with_a_body_and_no_content_type_is_capped(monkeypatch):
    monkeypatch.setattr(settings, "MAX_JSON_BODY_BYTES", 1000)
    receive = CountingBody(100_000, 100)
    status, body = call(_any_method_echo_app(), "/echo", receive,
                        {"Transfer-Encoding": "chunked"}, method="DELETE")
    assert (status, body["code"]) == (413, "BODY_TOO_LARGE")
    assert 1000 < receive.sent <= 1100


def test_non_json_body_within_the_limit_is_not_depth_scanned():
    depth = settings.MAX_JSON_DEPTH + 50
    nested = b"[" * depth + b"]" * depth
    status, body = call(_any_method_echo_app(), "/echo", _serve(nested, 13),
                        {"Content-Type": "text/plain", "Transfer-Encoding": "chunked"})
    assert (status, body) == (200, {"length": len(nested)})


def _upload_paths_app():
    up = FastAPI()

    @up.post("/api/v1/data/")
    @up.post("/api/v1/data/manifest")
    async def handler():
        return {"ok": True}

    up.add_middleware(BodyLimitMiddleware)
    return up


@pytest.mark.parametrize("path", ["/api/v1/data/", "/api/v1/data/manifest"])
def test_multipart_upload_is_not_read_by_the_middleware(path):
    receive = CountingBody(20_000_000, PIECE, refuse=True)
    status, _ = call(_upload_paths_app(), path, receive,
                     {"Content-Type": "multipart/form-data; boundary=x",
                      "Transfer-Encoding": "chunked"})
    assert (status, receive.calls) == (200, 0)


def test_non_multipart_body_on_an_upload_path_is_capped(monkeypatch):
    monkeypatch.setattr(settings, "MAX_JSON_BODY_BYTES", 1000)
    receive = CountingBody(100_000, 100)
    status, body = call(_upload_paths_app(), "/api/v1/data/", receive,
                        {"Content-Type": "text/plain", "Transfer-Encoding": "chunked"})
    assert (status, body["code"]) == (413, "BODY_TOO_LARGE")


def test_every_form_route_is_exempt_from_the_cap():
    """A route that takes multipart and is missing from the exempt set would
    have its uploads capped at MAX_JSON_BODY_BYTES. Read from the OpenAPI
    schema: app.routes holds FastAPI's included-router wrappers, not routes."""
    from app.middleware.body_limit import _MULTIPART_UPLOAD_PATHS
    form_routes = {
        path for path, ops in app.openapi()["paths"].items()
        for op in ops.values()
        if isinstance(op, dict)
        and set(op.get("requestBody", {}).get("content", {}))
        & {"multipart/form-data", "application/x-www-form-urlencoded"}
    }
    assert form_routes, "expected the data upload routes"
    for path in form_routes:
        assert path.rstrip("/") in _MULTIPART_UPLOAD_PATHS, path
        assert path.rstrip("/") + "/" in _MULTIPART_UPLOAD_PATHS, path
