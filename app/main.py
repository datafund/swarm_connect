# app/main.py
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.core.config import is_testnet_network, settings
from app.core.version import VERSION
from app.api.endpoints import stamps, data, wallet, pool, notary, chunks, debug, stamps_for_owner, pricing
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.utils import is_body_allowed_for_status_code
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from http import HTTPStatus
import asyncio
import logging
import time

# Configure basic logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)
# httpx2's request lines without the server's reason phrase or query (#608):
# the container log reaches the public deploy log.
from app.core import http_log  # noqa: E402
http_log.install()

# Captured at import so /health can report process age without reading /metrics.
_STARTED_MONOTONIC = time.monotonic()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler for startup/shutdown tasks."""
    # === Startup ===
    # Refuse to start with an x402 configuration that cannot take payment
    # safely: an unknown network, a missing pay-to address, or a mainnet
    # paired with the public test-network facilitator (#370).
    from app.x402.facilitator import check_facilitator_v2_support, validate_x402_config
    validate_x402_config()
    # Refuse to start with the notary enabled and a key that is missing,
    # malformed or a published example (#779). It was loaded on the first
    # notary request, so such a gateway started: with a malformed or published
    # key the notary routes answered 500, and with no key /notary/info said
    # available: false and sign=notary answered 400 NOTARY_NOT_CONFIGURED.
    from app.services import signing
    signing.validate_notary_config()
    # With x402 v2 enabled, the facilitator must list v2 exact on the network
    # in /supported, or the gateway does not start (#608, D3 in #596).
    await check_facilitator_v2_support()

    # Initialize shared HTTP client (must be first — other services depend on it)
    from app.services.http_client import init_client, close_client
    await init_client()

    # Load the stamp ownership registry before anything can register a batch.
    #
    # It was saved on every change but never loaded, so each restart (every
    # deploy) started with an empty registry: owners were denied their own
    # batches, and the pool's startup sync then rewrote the file with only its
    # own inventory, erasing the owners' records (#349). Loaded before the pool
    # starts for exactly that reason. An unreadable file stops startup rather
    # than being replaced (#378).
    from app.services.stamp_ownership import stamp_ownership_manager
    stamp_ownership_manager.load_on_startup()
    logger.info("Stamp ownership registry loaded")

    # Load bandwidth credit ledger so prepaid balances survive restarts. Loaded
    # with chunk upload off too: a replayed credit top-up can still write it.
    from app.services.bandwidth_credit import bandwidth_credit_manager
    bandwidth_credit_manager.load_on_startup()
    logger.info("Bandwidth credit ledger loaded")

    # Start stamp pool background task if enabled
    if settings.STAMP_POOL_ENABLED:
        from app.services.stamp_pool import stamp_pool_manager
        logger.info("Starting stamp pool background task")
        await stamp_pool_manager.start_background_task()

    # Start metrics background polling if enabled
    if settings.METRICS_ENABLED:
        from app.services.metrics import (
            start_metrics_background_task,
            gateway_info,
        )
        gateway_info.info({
            "version": VERSION,
            "environment": settings.GATEWAY_ENVIRONMENT,
            "x402_enabled": str(settings.X402_ENABLED),
            "pool_enabled": str(settings.STAMP_POOL_ENABLED),
            "notary_enabled": str(settings.NOTARY_ENABLED),
            "chunk_upload_enabled": str(settings.CHUNK_UPLOAD_ENABLED),
            "stamp_purchase_for_others_enabled": str(settings.STAMP_PURCHASE_FOR_OTHERS_ENABLED),
        })
        await start_metrics_background_task()

    # Build the first /health snapshot now, in the background (#588).
    from app.services import health_snapshot
    health_snapshot.start_refresh(bool(settings.X402_ENABLED))
    # Retry a failed or stalled payment-state write even with no paid traffic,
    # so a recovered disk stops refusing paid requests by itself (#585).
    if settings.X402_ENABLED:
        from app.x402.state_retry import start_state_write_retry_task
        await start_state_write_retry_task()

    yield

    await health_snapshot.stop()

    # === Shutdown ===
    # Stop the payment-state retry task before the state-write lanes shut down
    # below, so it cannot queue a write on a lane that is closing.
    from app.x402.state_retry import stop_state_write_retry_task
    await stop_state_write_retry_task()

    # Stop metrics background task
    if settings.METRICS_ENABLED:
        from app.services.metrics import stop_metrics_background_task
        await stop_metrics_background_task()

    # Stop stamp pool background task if running
    if settings.STAMP_POOL_ENABLED:
        from app.services.stamp_pool import stamp_pool_manager
        logger.info("Stopping stamp pool background task")
        await stamp_pool_manager.stop_background_task()

    # Paid stamp purchases still waiting on Bee (#400): give them a grace
    # period, then stop them with a refund record, before the client they use
    # is closed.
    from app.api.endpoints.stamps import drain_pending_purchases
    await drain_pending_purchases(settings.SHUTDOWN_PENDING_PURCHASE_GRACE_SECONDS)

    # Pending settlement-state writes (#553): wait for them, bounded, so a
    # write-ahead or resolution in progress is not cut off by the exit.
    from app.x402.settlement import shutdown_registry_io
    from app.x402.idempotency import shutdown_idempotency_io
    await asyncio.to_thread(shutdown_registry_io, 5.0)
    await asyncio.to_thread(shutdown_idempotency_io, 5.0)

    # Close shared HTTP client (must be last)
    await close_client()


# Network labels for the /docs description (#687); other networks show their id.
_NETWORK_LABELS = {
    "base": "Base mainnet", "base-mainnet": "Base mainnet", "eip155:8453": "Base mainnet",
    "base-sepolia": "Base Sepolia", "eip155:84532": "Base Sepolia",
}


def build_api_description() -> str:
    """The /docs description: alpha, and whether payments here are real money (#687).

    From the configured x402 network: on a mainnet, payments are real USDC;
    on a test network, test USDC with no real value. Links the alpha notice
    (TERMS_URL) and the feedback contact (SUPPORT_CONTACT) when they are set.
    """
    parts = ["**Alpha software.**"]
    if settings.X402_ENABLED:
        network = (settings.X402_NETWORK or "").strip()
        label = _NETWORK_LABELS.get(network.lower(), network or "an unknown network")
        if is_testnet_network(network):
            parts.append(f"Payments on this gateway use {label} test USDC, no real value.")
        else:
            parts.append(f"Payments on this gateway are real USDC on {label}; there are no "
                         "guarantees, and refunds should not be expected. Spend small amounts, "
                         "set a per-payment cap in your client, and test on the staging gateway "
                         "or the free tier first.")
    terms = (settings.TERMS_URL or "").strip()
    contact = (settings.SUPPORT_CONTACT or "").strip()
    if terms:
        parts.append(f"Alpha notice: {terms}")
    if contact:
        parts.append(f"Feedback and problem reports: {contact}")
    return "\n\n".join(parts)


app = FastAPI(
    # "(alpha)" marks the API docs page (/docs) and the OpenAPI title as alpha
    # software; the "/" welcome message keeps the plain project name.
    title=f"{settings.PROJECT_NAME} (alpha)",
    description=build_api_description(),
    version=VERSION,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",  # Standard location for OpenAPI spec
    lifespan=lifespan
)


# --- One error envelope (#381) ---
#
# Errors used to come in several shapes: {"detail": "text"}, {"detail": {code,
# message, ...}}, and others. The SDK and CLI read `code` from the top level,
# which none of them had. Every HTTPException now also carries `code` and
# `message` at the top level, next to `detail`.
#
# `detail` is left exactly as it was, so this adds fields and breaks nothing a
# client already reads. The x402 Payment Required body is also returned at the
# top level, as x402 v1 specifies (#372, app/x402/middleware.py), with its
# copy under `detail` kept. Codes are listed in docs/error-codes.md.
def error_envelope(status_code: int, detail) -> dict:
    """Build {detail, code, message} for an error response.

    `code` is the one the endpoint raised, or HTTP_<status> when it raised none.
    `message` is the endpoint's own message, else its `error` text, else the
    detail string itself, else the standard status phrase.
    """
    code = message = None
    if isinstance(detail, dict):
        code = detail.get("code")
        message = detail.get("message") or detail.get("error")
        if message is None and isinstance(detail.get("detail"), str):
            message = detail["detail"]
    elif isinstance(detail, str):
        message = detail
    if not isinstance(code, str) or not code:
        code = f"HTTP_{status_code}"
    if not message:
        try:
            message = HTTPStatus(status_code).phrase
        except ValueError:
            message = "Error"
    return {"detail": detail, "code": code, "message": str(message)}


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc: StarletteHTTPException):
    # Same as FastAPI's default handler, plus the top-level code and message.
    headers = getattr(exc, "headers", None)
    if not is_body_allowed_for_status_code(exc.status_code):
        return Response(status_code=exc.status_code, headers=headers)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_envelope(exc.status_code, exc.detail),
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc: RequestValidationError):
    # Same `detail` list FastAPI returns by default, plus code and message.
    return JSONResponse(
        status_code=422,
        content={
            "detail": jsonable_encoder(exc.errors()),
            "code": "VALIDATION_ERROR",
            "message": "The request is invalid; see detail for the fields.",
        },
    )


# Add request body size limiting (every Content-Type, #717) and JSON depth limiting
from app.middleware.body_limit import BodyLimitMiddleware
app.add_middleware(BodyLimitMiddleware)
logger.info(f"Request body limits enabled: max {settings.MAX_JSON_BODY_BYTES} bytes, max depth {settings.MAX_JSON_DEPTH}")

# Global per-IP rate limiting, whether or not x402 is enabled (#352).
#
# It used to be installed only when x402 was off, on the grounds that x402 has
# its own limiter. That limiter only covers free-tier requests to the protected
# POST routes, so with x402 on (as in production) every other route, including
# downloads and paid requests, had no limit at all. The x402 free-tier limit
# still applies on top, as the stricter inner limit for free writes.
if settings.RATE_LIMIT_ENABLED:
    from app.middleware.rate_limit import RateLimitMiddleware
    app.add_middleware(RateLimitMiddleware)
    logger.info(f"Global rate limiting enabled: {settings.RATE_LIMIT_PER_MINUTE}/min + {settings.RATE_LIMIT_BURST} burst")

# Blocklist (#379). Added after the rate limiter, so it runs before it (outer).
if settings.X402_BLACKLIST_IPS.strip():
    from app.middleware.access_list import AccessListMiddleware
    app.add_middleware(AccessListMiddleware, blocked=settings.X402_BLACKLIST_IPS)
    logger.info("IP blocklist enabled")
# Documented but deliberately not implemented: an allowlist that skips payment
# would give paid operations away to anyone who can appear from a listed
# address. Say so rather than silently ignore it.
if settings.X402_WHITELIST_IPS.strip():
    logger.warning("X402_WHITELIST_IPS is set but has no effect: listed IPs do not bypass payment. "
                   "Remove it to silence this warning.")

# Add x402 payment middleware if enabled (must be added before CORS)
if settings.X402_ENABLED:
    from app.x402.middleware import X402Middleware
    app.add_middleware(X402Middleware)
    logger.info("x402 middleware enabled")

# Bee call gate (#588): marks each request so its Bee calls take request slots,
# turns a request whose own Bee call was refused into 503 BEE_BUSY with
# Retry-After, and refuses paid routes before payment when no slot is free.
# Added after the rate limiter and x402 so it wraps them, and before the client
# metrics and CORS so they see its 503. Does nothing when BEE_CALL_GATE_ENABLED
# is false (checked per request).
from app.middleware.bee_gate import BeeGateMiddleware
app.add_middleware(BeeGateMiddleware)

# Record which client types we serve and whether we serve them (#347).
#
# Added AFTER the rate limiter and x402 so that it WRAPS them. Starlette runs the
# most recently added middleware outermost, so this sees the final response —
# including the 429 from the rate limiter and the 402 from x402, which are the
# two outcomes the counter exists to surface. Added before it, it would only ever
# see responses those two allowed through.
if settings.METRICS_ENABLED:
    from app.middleware.client_metrics import ClientMetricsMiddleware
    app.add_middleware(ClientMetricsMiddleware)
    logger.info("Client-type metrics enabled")

# Heaviest callers per window, by keyed hash tag (#588). Outside the rate
# limiter, the blocklist and x402, so refused floods are counted too.
if settings.TOP_CALLERS_ENABLED:
    from app.middleware.top_callers import TopCallersMiddleware
    app.add_middleware(TopCallersMiddleware)

# Add CORS middleware for browser-based SDK usage
# IMPORTANT: Add CORS last so it wraps all other middleware.
# This ensures CORS headers are added to ALL responses, including 402s from x402.
cors_origins = settings.get_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
    allow_methods=["*"],
    allow_headers=["*"],
    # Browsers hide every response header not listed here from page scripts,
    # so a browser client could not read its settlement receipt, how long to
    # back off, or its remaining free-tier quota (#385).
    # PAYMENT-REQUIRED and PAYMENT-RESPONSE are the x402 v2 names for the 402
    # requirements and the settlement receipt. The gateway does not send them
    # yet (epic #596); they are listed now so browser v2 clients can read them
    # once it does (#603).
    expose_headers=[
        "X-PAYMENT-RESPONSE", "X-Payment-Mode", "X-Payment-Transaction",
        "Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset",
        "X-Swarm-Reference", "Content-Disposition",
        "PAYMENT-REQUIRED", "PAYMENT-RESPONSE",
    ],
)
logger.info(f"CORS enabled for origins: {cors_origins}")

# Add Prometheus metrics endpoint if enabled
if settings.METRICS_ENABLED:
    from prometheus_fastapi_instrumentator import Instrumentator
    instrumentator = Instrumentator(
        should_group_status_codes=False,
        should_ignore_untemplated=True,
        excluded_handlers=["/metrics"],
    )
    instrumentator.instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)
    logger.info("Prometheus metrics enabled at /metrics")

# Build x402 dependency list for protected routers (stamps, data)
if settings.X402_ENABLED:
    from app.x402.dependency import require_x402_payment
    x402_deps = [Depends(require_x402_payment)]
else:
    x402_deps = []

# Include the API router(s)
# The prefix ensures all routes start with /api/v1
# Stamps and data routers get the x402 dependency (checks POST methods only)
app.include_router(stamps.router, prefix=f"{settings.API_V1_STR}/stamps", tags=["stamps"], dependencies=x402_deps)
app.include_router(data.router, prefix=f"{settings.API_V1_STR}/data", tags=["data"], dependencies=x402_deps)
app.include_router(wallet.router, prefix=f"{settings.API_V1_STR}", tags=["wallet"])
# Pool: payment is OPTIONAL rather than required. A caller presenting an
# X-PAYMENT header has it settled and bypasses the daily allowance; one
# presenting none falls through to the allowance and is refused by the handler
# with a message naming the paid route if it is spent. Using the mandatory
# dependency here would answer 402 to every existing caller, none of which sends
# a payment header.
if settings.X402_ENABLED:
    from app.x402.dependency import settle_payment_if_offered
    pool_deps = [Depends(settle_payment_if_offered)]
else:
    pool_deps = []
app.include_router(pool.router, prefix=f"{settings.API_V1_STR}/pool", tags=["pool"], dependencies=pool_deps)
app.include_router(notary.router, prefix=f"{settings.API_V1_STR}/notary", tags=["notary"])
# Chunk forwarding (Flow A). Router is always mounted; the handler guards on
# CHUNK_UPLOAD_ENABLED (returns 404 when off). The x402 dependency gates only the
# credit top-up (POST /chunks/credit, listed in PROTECTED_ENDPOINTS); the chunk
# upload itself spends prepaid credit via a bearer token, not a per-request payment.
app.include_router(chunks.router, prefix=f"{settings.API_V1_STR}/chunks", tags=["chunks"], dependencies=x402_deps)
# Signature-gated read-only Bee diagnostics proxy. Always mounted; the handler
# returns 404 unless DEBUG_ALLOWED_ADDRESSES is configured.
app.include_router(debug.router, prefix=f"{settings.API_V1_STR}/debug", tags=["debug"])
# Flow B: create batch for an external owner. Carries the x402 dependency (#229) so,
# when x402 is enabled, the caller pays for the service via the /api/v1/stamps/ protected
# prefix; the handler is also 404'd + guarded (toggle off by default, allow-list + caps)
# so the on-chain spend path is never open.
app.include_router(stamps_for_owner.router, prefix=f"{settings.API_V1_STR}/stamps", tags=["stamps"], dependencies=x402_deps)
# Price quotes (#381). No x402 dependency: learning a price must never cost one.
app.include_router(pricing.router, prefix=f"{settings.API_V1_STR}", tags=["pricing"])

# Shown in OpenAPI (#602): the x402 block, present only when payments are enabled.
_HEALTH_X402_EXAMPLE = {
    "status": "ok",
    # Both null when not configured (#686).
    "terms_url": "https://example.org/alpha-notice",
    "support_contact": "support@example.org",
    "x402": {
        "enabled": True,
        "versions": [1],
        "free_tier": {"enabled": True, "rate_limit_per_minute": 3, "header": "X-Payment-Mode: free"},
    },
}


@app.get("/", summary="Health Check", tags=["default"], responses={200: {
    "description": ("Gateway health. `x402.versions` lists the x402 protocol versions a payment is "
                    "accepted in (only when x402 is enabled). The example shows only some fields."),
    "content": {"application/json": {"example": _HEALTH_X402_EXAMPLE}},
}})
@app.get("/health", summary="Health Check", tags=["default"], include_in_schema=False)
async def read_root():
    """
    Health check endpoint. Use this to discover gateway capabilities before making requests.

    **Response fields**:
    - `status`: "ok" | "degraded" | "critical"
    - `message`: Gateway name
    - `terms_url`: where the alpha notice is published (`TERMS_URL`), or null
    - `support_contact`: feedback and problem-report contact (`SUPPORT_CONTACT`),
      not a refund channel, or null
    - `version`: gateway build
    - `uptime_seconds`: seconds since this process started — a drop means it was
      restarted or redeployed
    - `bee_node`: the Bee node's identity and build (`overlay`, `version`, `api_version`,
      `bee_status`), connectivity (`mode`, `connected_peers`, `population`, `reachability`,
      `network_availability`), reserve/radius (`storage_radius`, `committed_depth`,
      `reserve_size`, `reserve_size_within_radius`, `pullsync_rate`, `batch_commitment`),
      chain sync (`last_synced_block`, `chain_tip`, `chain_sync_lag_blocks`), plus a
      `healthy` flag, `api_reachable` (false when the Bee API answered nothing;
      `status` is then `degraded`, #589) and advisory `warnings`. When the
      snapshot is too old to trust, `healthy` is false, `api_reachable` is null
      (unknown) and a warning says the Bee state is unknown
    - `snapshot`: the Bee node and wallet fields come from a snapshot refreshed at
      most every `max_age_seconds`; `age_seconds` is how old this one is, and
      `warnings` says when refreshes are failing. A failed refresh alone is
      advisory; once the snapshot is also older than
      HEALTH_SNAPSHOT_MAX_TRUSTED_AGE_SECONDS it is too old to trust, `status` is
      `degraded` and paid requests are refused (#589)
    - `state`: gateway state files, with advisory `warnings` (fixed text) that never
      change `status`: for example, ownership registry saves are refused because the
      pre-migration copy cannot be written, so changes are lost on restart
    - `x402` (when payments enabled): wallet status, free tier availability, and warnings

    **When x402 payments are enabled**, the response includes:
    - `x402.enabled`: true
    - `x402.versions`: the x402 protocol versions a payment is accepted in, for
      example `[1]` (v1, the `X-PAYMENT` header)
    - `x402.free_tier.enabled`: whether free tier access is available
    - `x402.free_tier.rate_limit_per_minute`: requests allowed per minute on free tier
    - `x402.free_tier.header`: the exact header to add for free tier access
    - `x402.base_wallet`: the USDC pay-to wallet and its Base ETH balance, as
      information only (#663): the facilitator pays settlement gas, so the
      balance never changes `status`; `ok` is always true, `is_critical` always
      false, `informational` true, and `fetched` says whether it was read
    - `x402.bee_gnosis_wallet`: Bee node wallet balances

    **Integrator quick start** (when x402 is enabled and free tier is available):
    1. Call `GET /health` — check `x402.free_tier.enabled` is `true`
    2. Add header `X-Payment-Mode: free` to all POST requests
    3. Acquire a stamp: `POST /api/v1/pool/acquire`
    4. Upload data: `POST /api/v1/data/?stamp_id=...`
    5. Download data: `GET /api/v1/data/{reference}` (always free, no headers needed);
       a file of a collection: `GET /api/v1/data/{reference}/{path}`
    """
    logger.debug("Health check endpoint accessed.")

    # The upstream reads (Bee node, Bee wallet and chequebook, Base RPC) come
    # from a snapshot refreshed at most every HEALTH_SNAPSHOT_TTL_SECONDS, so a
    # request costs no upstream call (#588). The rest is local and per request.
    from app.services import health_snapshot
    snapshot = await health_snapshot.get_snapshot(bool(settings.X402_ENABLED))
    return build_health_response(snapshot)


SNAPSHOT_NOT_READY = "health snapshot not ready yet: the gateway is starting or cannot reach its upstreams"
SNAPSHOT_TOO_OLD = ("health snapshot too old to trust: its refreshes keep failing; "
                    "paid requests are refused until it is fresh again")
BEE_STATE_UNKNOWN = ("Bee node state unknown: the health snapshot is too old to trust "
                     "(its refreshes keep failing); the other fields are from the last one")
BEE_SUMMARY_FAILED = "could not summarize the Bee node status; see the gateway log"


def build_health_response(snapshot) -> dict:
    """The /health body from a snapshot of the upstream reads and local state.

    `snapshot` is an app.services.health_snapshot.HealthSnapshot, or None when
    there is none yet. Every rule that sets `status` is here.
    """
    from app.services import health_snapshot

    response_data = {
        "status": "ok",
        "message": f"Welcome to {settings.PROJECT_NAME}",
        # What a paid request buys, what happens on failure, and that data
        # lives only as long as its stamp (#383).
        "terms_url": (settings.TERMS_URL or "").strip() or None,
        # Feedback and problem reports (#686); not a refund channel.
        "support_contact": (settings.SUPPORT_CONTACT or "").strip() or None,
        # Build and process age. Both were previously only readable from /metrics,
        # which is not public any more (#188) — and they are the two fields an
        # external checker needs to tell whether the gateway was redeployed or
        # restarted underneath it. provenance-smasher uses exactly this to
        # distinguish a real test failure from a container that went away
        # mid-run, which had already caused one false failure.
        #
        # Uptime falling is the reliable signal: redeploying the same commit
        # leaves the version string unchanged.
        #
        # Neither is a disclosure this endpoint was not already making. It
        # reports the Bee node's version, api_version and overlay in the same
        # response.
        "version": VERSION,
        "uptime_seconds": round(time.monotonic() - _STARTED_MONOTONIC, 1),
    }

    # How old the upstream part of this answer is (#588). A failed refresh
    # alone is advisory. A snapshot too old to trust (its refreshes keep
    # failing, #589) makes the answer `degraded`: nothing in it is known to
    # still hold, and paid requests are refused until it is fresh again.
    snapshot_warnings = []
    if snapshot is None:
        snapshot_warnings.append(SNAPSHOT_NOT_READY)
    else:
        failure = health_snapshot.last_failure()
        if failure:
            snapshot_warnings.append(f"the last {failure}; this answer is "
                                     f"{round(snapshot.age())} s old")
        if health_snapshot.too_old(snapshot):
            snapshot_warnings.append(SNAPSHOT_TOO_OLD)
            response_data["status"] = "degraded"
    response_data["snapshot"] = {
        "age_seconds": None if snapshot is None else round(snapshot.age(), 1),
        "max_age_seconds": settings.HEALTH_SNAPSHOT_TTL_SECONDS,
        "warnings": snapshot_warnings,
    }

    # Bee node connectivity/health — surfaces whether the node can actually reach
    # the network (networkAvailability), peer count, mode, reserve, plus node identity,
    # build version and chain-sync position. Always included. A node
    # with networkAvailability != Available accepts uploads (201) that may not
    # propagate, so flag it here.
    #
    # `degraded`, never `critical`, for a Bee node that cannot be reached
    # (#589): `critical` is for blocking errors, and the SDK reads it as "gateway
    # down" (#108 kept Bee connectivity out of it). Without a snapshot nothing
    # is known to be OK, so that is `degraded` too.
    if snapshot is None:
        response_data["bee_node"] = {"healthy": False, "api_reachable": None,
                                     "warnings": [SNAPSHOT_NOT_READY]}
        response_data["status"] = "degraded"
    elif snapshot.node is None:
        # The summary could not be built. bee_node.healthy is still reported:
        # external probes read it (#586).
        response_data["bee_node"] = {"healthy": False, "api_reachable": False,
                                     "warnings": [BEE_SUMMARY_FAILED]}
        response_data["status"] = "degraded"
    else:
        node = snapshot.node
        response_data["bee_node"] = node
        # Downgrade on a definitive bad signal: the node cannot be reached at
        # all (#589), or it is reached but reports the network unreachable
        # (uploads won't propagate). Warmup and a node still starting up are
        # surfaced via bee_node.warnings but don't flip the gateway to degraded.
        if node.get("api_reachable") is False:
            response_data["status"] = "degraded"
        if node.get("network_availability") == "Unavailable" and response_data["status"] == "ok":
            response_data["status"] = "degraded"

    # A snapshot too old to trust says nothing about the Bee node now (#589):
    # its last bee_node.healthy, possibly true, would otherwise be served for
    # as long as refreshes keep failing, and external probes read only that
    # field (#586). A copy: the snapshot and the summary cache are shared.
    if snapshot is not None and health_snapshot.too_old(snapshot):
        stale = dict(response_data["bee_node"])
        stale["healthy"] = False
        stale["api_reachable"] = None
        stale["warnings"] = list(stale.get("warnings") or []) + [BEE_STATE_UNKNOWN]
        response_data["bee_node"] = stale
        response_data["status"] = "degraded"

    # Gateway state files. A registry that cannot save loses every ownership
    # change on restart (#558). The warning is advisory and never changes
    # `status`: anything that treats a non-ok status as unhealthy could restart
    # the container, and a restart is what loses those changes. The text is
    # fixed (no path, no exception text); the ERROR log has the details.
    from app.services.stamp_ownership import stamp_ownership_manager
    response_data["state"] = {"warnings": stamp_ownership_manager.health_warnings()}

    # If x402 is enabled, include wallet status
    if settings.X402_ENABLED:
        if snapshot is not None and snapshot.gnosis is not None:
            base_eth = snapshot.base_eth or {}
            gnosis = snapshot.gnosis
        else:
            # Not read yet: nothing is known to be OK.
            base_eth = {}
            gnosis = {"can_accept": None, "warnings": [SNAPSHOT_NOT_READY], "errors": []}

        warnings = []
        errors = []

        # The pay-to balance is informational only (#371, #663): the facilitator
        # pays settlement gas and the pay-to address never sends a transaction,
        # so a low or zero balance (correct for a cold wallet or a new Safe) is
        # not a fault and adds no warning or error.
        warnings.extend(gnosis.get("warnings", []))
        errors.extend(gnosis.get("errors", []))

        # Payment state the gateway could not read or write (#553): paid
        # requests are refused, unpaid, until an operator repairs it.
        from app.x402.settlement import outcome_unknown
        from app.x402.idempotency import idempotency_store
        payment_state_down = False
        # Public: the code and a short cause only. Paths and exception text
        # are in the gateway log.
        cause = outcome_unknown.public_cause()
        if cause:
            payment_state_down = True
            warnings.append(f"PAYMENT_STATE_UNAVAILABLE: {cause}; every paid request gets 503 "
                            "until it is repaired (details in the gateway log)")
        idem_cause = idempotency_store.public_cause()
        if idem_cause:
            warnings.append(f"IDEMPOTENCY_UNAVAILABLE: {idem_cause}; paid requests with an "
                            "Idempotency-Key get 503 until it is repaired (details in the gateway log)")

        # Determine overall status
        # Never return 503 — the gateway should always be reachable so
        # operators can see what's wrong. Docker healthcheck and reverse
        # proxy rely on 200; returning 503 causes a cascading failure
        # where the container is marked unhealthy and users see nothing.
        if len(errors) > 0:
            response_data["status"] = "critical"
        elif not gnosis["can_accept"] or payment_state_down:
            # can_accept is false when the xBZZ or xDAI balance could not be
            # read (#589); paid requests are then refused before payment.
            response_data["status"] = "degraded"

        # Add x402 details
        from app.x402.payment_headers import accepted_x402_versions
        response_data["x402"] = {
            "enabled": True,
            # The x402 protocol versions a payment is accepted in (#602).
            "versions": list(accepted_x402_versions()),
            "free_tier": {
                "enabled": settings.X402_FREE_TIER_ENABLED,
                "rate_limit_per_minute": settings.X402_FREE_TIER_RATE_LIMIT,
                "header": "X-Payment-Mode: free",
            },
            # Information only (#663): the pay-to wallet needs no ETH, so
            # `ok` is always true and `is_critical` always false, and nothing
            # here reaches `warnings`, `errors` or `status`. The keys are kept
            # so existing readers keep parsing; there are no thresholds, so
            # threshold_eth and critical_eth are null. `fetched` is false when
            # the balance could not be read (balance_eth is then 0.0, not a
            # real balance).
            "base_wallet": {
                "address": base_eth.get("address"),
                "balance_eth": base_eth.get("balance_eth"),
                "threshold_eth": None,
                "critical_eth": None,
                "ok": True,
                "is_critical": False,
                "informational": True,
                "fetched": bool(base_eth.get("fetched", False)),
            },
            "bee_gnosis_wallet": {
                "wallet_address": gnosis.get("wallet_address"),
                "chequebook_address": gnosis.get("chequebook_address"),
                "can_accept": gnosis.get("can_accept"),
                "xbzz_ok": gnosis.get("xbzz_ok"),
                "xdai_ok": gnosis.get("xdai_ok"),
                "chequebook_ok": gnosis.get("chequebook_ok"),
                "balances": gnosis.get("balances"),
            },
            "warnings": warnings,
            "errors": errors,
        }

    return response_data

# --- Placeholder for Future Enhancements ---

# TODO: Add Security Dependencies when implementing Auth
# (e.g., app.include_router(..., dependencies=[Depends(verify_api_key)]))

# TODO: Add HTTPS handling - typically done via a reverse proxy (Nginx, Caddy) in production.
# Uvicorn can handle it directly for dev/testing (--ssl-keyfile, --ssl-certfile)
