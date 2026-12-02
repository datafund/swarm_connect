# app/middleware/body_limit.py
"""
Request body size and JSON depth limiting middleware.

Protects against denial-of-service attacks using oversized request bodies
of any Content-Type (#717) or deeply nested JSON payloads. Deeply nested
JSON (100+ levels) can cause Python's json parser to consume excessive
CPU/memory, hanging the event loop.

Configuration (app/core/config.py):
- MAX_JSON_BODY_BYTES: Maximum body size for every non-upload request (default 1 MB)
- MAX_JSON_DEPTH: Maximum nesting depth (default 20)
"""
import logging

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.core.config import settings
from app.core.json_depth import json_depth_within

logger = logging.getLogger(__name__)


def _error(code: str, message: str) -> dict:
    """Error body in the gateway's envelope (#381): `detail` as before, plus
    `code` and `message` at the top level. Built here because a middleware
    response never reaches the app's HTTPException handler."""
    return {"detail": message, "code": code, "message": message}


def _check_nesting_depth(data: bytes, max_depth: int) -> bool:
    """
    True if the JSON nesting depth is within limit, False if exceeded.

    Brackets inside JSON strings are ignored. The check itself is shared with
    the notary document check (#695), see app/core/json_depth.py.
    """
    return json_depth_within(data, max_depth)


# The chunk upload route, with and without its trailing slash (the latter only
# redirects). Exact paths: other spellings are not the route.
_CHUNK_UPLOAD_PATHS = {f"{settings.API_V1_STR}/chunks", f"{settings.API_V1_STR}/chunks/"}

# The routes that take multipart file uploads, with and without the trailing
# slash. Exact paths, like the chunk route; tests/test_body_limit_streaming.py
# requires every form route of the app to be listed here.
_MULTIPART_UPLOAD_PATHS = {
    f"{settings.API_V1_STR}{path}{slash}"
    for path in ("/data", "/data/manifest") for slash in ("", "/")
}


def _too_large(max_bytes: int) -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content=_error("BODY_TOO_LARGE", f"Request body too large. "
                       f"Maximum size is {max_bytes} bytes."),
    )


async def _read_capped(request: Request, max_bytes: int):
    """The request body, or None as soon as it is over max_bytes.

    Reading stops at the first message that takes the total over the limit, so
    at most max_bytes plus that message is held. A body within the limit is
    stored as `request._body`, which is what `request.body()` does: the
    BaseHTTPMiddleware request replays it to the route from there.
    """
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > max_bytes:
            return None
    request._body = bytes(body)
    return request._body


class BodyLimitMiddleware(BaseHTTPMiddleware):
    """
    Middleware to limit request body size and JSON nesting depth.

    Every request body is capped at MAX_JSON_BODY_BYTES, whatever its
    Content-Type (#717): FastAPI reads the whole body of a route that does not
    take a form, whatever the Content-Type says, before it rejects the type.
    Exempt are chunk uploads (their own cap, #696) and multipart uploads to the
    form upload routes (MAX_UPLOAD_SIZE_MB at the endpoint). The depth check
    runs only on bodies parsed as JSON.
    """

    async def dispatch(self, request: Request, call_next):
        # Raw chunk uploads read their own body with their own, much smaller,
        # cap (#696). Skipped whatever the Content-Type: a JSON one used to send
        # a chunk upload through the read below.
        if request.url.path in _CHUNK_UPLOAD_PATHS:
            return await call_next(request)

        content_type = (request.headers.get("content-type") or "").lower()

        # File uploads, only on the routes that take them. Multipart sent to
        # any other route is read whole by FastAPI, so it is capped below.
        if (content_type.startswith("multipart/form-data")
                and request.url.path in _MULTIPART_UPLOAD_PATHS):
            return await call_next(request)

        # No Content-Type on a method that carries no body. DELETE is not
        # exempt: a DELETE route with a body would be parsed as JSON.
        if not content_type and request.method in ("GET", "HEAD", "OPTIONS"):
            return await call_next(request)

        # FastAPI parses a body with no Content-Type as JSON (#354), so those
        # get the depth check too. Other types never do: their bytes are not
        # JSON, and only the size applies (#717).
        is_json = "json" in content_type or not content_type

        max_bytes = settings.MAX_JSON_BODY_BYTES
        max_depth = settings.MAX_JSON_DEPTH

        # Fast reject via Content-Length header
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > max_bytes:
                    logger.warning(
                        f"Request body rejected: Content-Length {content_length} "
                        f"exceeds limit of {max_bytes} bytes"
                    )
                    return _too_large(max_bytes)
            except ValueError:
                pass

        # Read body for actual size and depth check, stopping once it is over
        # the limit: request.body() read all of it first, so a chunked body
        # with no Content-Length was buffered whatever its size (#696).
        body = await _read_capped(request, max_bytes)

        if body is None:
            logger.warning(f"Request body rejected: over the limit of {max_bytes} bytes")
            return _too_large(max_bytes)

        if is_json and body and not _check_nesting_depth(body, max_depth):
            logger.warning(f"JSON body rejected: nesting depth exceeds {max_depth} levels")
            return JSONResponse(
                status_code=400,
                content=_error("JSON_TOO_DEEP", f"JSON nesting too deep. "
                               f"Maximum depth is {max_depth} levels."),
            )

        return await call_next(request)
