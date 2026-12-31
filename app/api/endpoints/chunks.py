# app/api/endpoints/chunks.py
import logging
import re
from typing import Optional

import httpx2
from fastapi import APIRouter, Header, HTTPException, Query, Request, status

from app.core.client_ip import get_client_key
from app.x402.settlement import request_nonce, settle_payment
from app.x402.openapi_docs import paid_route_openapi
from app.api.models.chunk import ChunkUploadResponse, CreditTopUpResponse, TokenRotationResponse
from app.core.config import settings
from app.services.bandwidth_credit import (
    BYTES_PER_MB, CREDIT_TOKEN_HEADER, bandwidth_credit_manager, invalid_topup_mb_detail, parse_topup_mb,
    valid_topup_mb,
)
from app.services.bandwidth_free_tier import free_tier_tracker
from app.services.metrics import (
    bandwidth_topup_bytes_total,
    bandwidth_topups_total,
    chunk_upload_bytes_total,
    chunk_uploads_total,
)
from app.services.http_client import exc_text
from app.services.swarm_api import (
    CHUNK_UPLOAD_TIMEOUT_SECONDS,
    is_bee_could_not_sync,
    is_upload_read_timeout,
    upload_chunk_to_swarm,
    upload_sync_failed_detail,
    upload_timeout_detail,
)
from app.x402.audit import AuditEventType, log_audit_event
from app.x402.middleware import get_client_ip

logger = logging.getLogger(__name__)
router = APIRouter()

# A marshaled postage stamp is 113 bytes = 226 hex characters:
#   batchID[0:32] + index[32:40] + timestamp[40:48] + signature[48:113]
MARSHALED_STAMP_HEX_LEN = 226
_HEX_RE = re.compile(r"^[A-Fa-f0-9]+\Z")

# CREDIT_TOKEN_HEADER (imported above) is the header the client presents its
# prepaid bandwidth credit token in.

# 1 MB = 10^6 bytes (consistent with the per-GB bandwidth pricing).
# Imported rather than redefined: pricing and crediting must convert MB to
# bytes identically, and two copies of this constant is how they stop doing so.


def _validate_marshaled_stamp(stamp: str) -> str:
    """Validate and normalize the client-supplied marshaled stamp.

    Accepts an optional 0x prefix. Raises HTTP 400 if the value is not
    well-formed hex of the expected length. Returns the bare hex string.
    """
    s = stamp[2:] if stamp[:2].lower() == "0x" else stamp
    if not _HEX_RE.match(s) or len(s) != MARSHALED_STAMP_HEX_LEN:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "INVALID_STAMP",
                "message": (
                    "Swarm-Postage-Stamp must be a hex-encoded 113-byte marshaled stamp "
                    f"({MARSHALED_STAMP_HEX_LEN} hex characters)."
                ),
            },
        )
    return s


def _chunk_too_large(max_bytes: int) -> HTTPException:
    return HTTPException(
        status_code=413,  # Content Too Large
        detail={
            "code": "CHUNK_TOO_LARGE",
            "message": f"Chunk exceeds the maximum size of {max_bytes} bytes.",
            "max_bytes": max_bytes,
        },
    )


async def _read_chunk_body(request: Request, max_bytes: int) -> bytes:
    """Read the chunk body, refusing with 413 as soon as it is over max_bytes.

    A declared Content-Length over the limit is refused before anything is
    read. Otherwise (chunked transfer encoding, or a length that understates the
    body) the stream is read message by message and reading stops at the first
    message that takes the total over the limit, so what is kept never exceeds
    max_bytes plus that one message. `request.body()` used to read the whole
    body first, whatever its size (#696).
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise _chunk_too_large(max_bytes)
        except ValueError:
            pass  # the server refuses a malformed length; the read below caps anyway
    body = bytearray()
    async for part in request.stream():
        body += part
        if len(body) > max_bytes:
            raise _chunk_too_large(max_bytes)
    return bytes(body)


def _topup_info() -> dict:
    """Payment guidance returned in 402 responses for the credit flow."""
    return {
        "topup_endpoint": "POST /api/v1/chunks/credit",
        "min_topup_mb": settings.BANDWIDTH_CREDIT_MIN_TOPUP_MB,
        "price_usd_per_gb": settings.X402_BANDWIDTH_USD_PER_GB,
        "credit_token_header": CREDIT_TOKEN_HEADER,
    }


@router.post(
    "/credit",
    response_model=CreditTopUpResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Top up prepaid bandwidth credit (x402)",
    openapi_extra=paid_route_openapi([201]),
)
async def top_up_credit(
    request: Request,
    mb: str = Query(
        ...,
        description=(
            "Amount of bandwidth credit to add, as a whole number of megabytes "
            "(1 MB = 10^6 bytes). Accepted as a string and parsed by the same "
            "function the payment is priced from, so the amount charged and the "
            "amount credited cannot diverge. Values such as '100.0' are rejected."
        ),
        example="100",
    ),
    rotate_token: bool = Query(
        False,
        description=(
            "Replace the account's bearer token and revoke the old one. Use this "
            "if the token may have leaked: the payment proves control of the "
            "wallet, so it works even if someone else has already rotated it."
        ),
    ),
) -> CreditTopUpResponse:
    """
    Add prepaid bandwidth credit with a single x402 payment.

    The payment is priced from the requested `mb` at `X402_BANDWIDTH_USD_PER_GB`. The
    credit is bound to the verified x402 payer wallet, and the response returns a bearer
    token to present (via the `X-Bandwidth-Credit-Token` header) on chunk uploads. One
    top-up funds many uploads, so per-chunk requests never hit the minimum-price floor.
    """
    # Taken as a string and parsed here rather than by Pydantic: Pydantic's int
    # coercion accepts "1000000.0", the x402 pricing dependency's int() does not,
    # and that disagreement let a caller be charged for the minimum while being
    # credited a thousand times more. Both now use parse_topup_mb
    # (through valid_topup_mb here).
    # The x402 dependency applies the same rule before payment (#427).
    parsed_mb = valid_topup_mb(mb)
    if parsed_mb is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=invalid_topup_mb_detail(mb),
        )
    mb = parsed_mb
    # Note: a value below BANDWIDTH_CREDIT_MIN_TOPUP_MB is rejected further down
    # with TOPUP_TOO_SMALL rather than floored. The pricing dependency floors it
    # instead, which is harmless precisely because the request is refused here.
    if not settings.CHUNK_UPLOAD_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Chunk upload is not enabled on this gateway.")

    if not settings.X402_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "BILLING_DISABLED",
                "message": "Bandwidth credit top-up requires x402 billing, which is disabled on this gateway.",
            },
        )

    min_mb = settings.BANDWIDTH_CREDIT_MIN_TOPUP_MB
    if mb < min_mb:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "TOPUP_TOO_SMALL",
                "message": f"Minimum top-up is {min_mb} MB.",
                "min_topup_mb": min_mb,
            },
        )

    # Mirrors the minimum. Without a ceiling a single request can credit an
    # unbounded amount; the payment is priced first, so economics discourage it,
    # but that rests on pricing and crediting agreeing about the number — which
    # is precisely what could not be assumed before they shared one parser.
    max_mb = settings.BANDWIDTH_CREDIT_MAX_TOPUP_MB
    if mb > max_mb:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "TOPUP_TOO_LARGE",
                "message": f"Maximum single top-up is {max_mb} MB.",
                "max_topup_mb": max_mb,
            },
        )

    # The x402 dependency must have settled a paid request for this to be a real top-up.
    x402_mode = getattr(request.state, "x402_mode", None)
    payer = getattr(request.state, "x402_payer", None)
    if x402_mode != "paid" or not payer:
        raise HTTPException(
            status_code=402,
            detail={
                "code": "PAYMENT_REQUIRED",
                "message": "Bandwidth credit top-up requires a paid x402 payment (free tier cannot fund credit).",
            },
        )

    await settle_payment(request)
    credited_bytes = mb * BYTES_PER_MB
    new_balance = bandwidth_credit_manager.credit(payer, credited_bytes)
    try:
        token = bandwidth_credit_manager.issue_token(payer, rotate=rotate_token)
    except Exception as e:
        # The credit above is already booked; only the rotation failed.
        logger.error(f"Credit token rotation on top-up for {payer[:10]}… could not be saved: {e}")
        token = bandwidth_credit_manager.issue_token(payer)
    if rotate_token:
        logger.info(f"Credit token rotated by paid top-up for {payer[:10]}…")

    bandwidth_topups_total.labels(status="success").inc()
    bandwidth_topup_bytes_total.inc(credited_bytes)

    log_audit_event(
        event_type=AuditEventType.CREDIT_TOPPED_UP,
        data={"credited_bytes": credited_bytes, "balance_bytes": new_balance, "mb": mb,
              "nonce": request_nonce(request)},
        wallet_address=payer,
    )

    return CreditTopUpResponse(
        address=payer,
        token=token,
        credited_bytes=credited_bytes,
        balance_bytes=new_balance,
    )


@router.post(
    "/token/rotate",
    response_model=TokenRotationResponse,
    summary="Replace the bandwidth credit bearer token",
)
async def rotate_credit_token(
    request: Request,
    x_bandwidth_credit_token: Optional[str] = Header(None, alias=CREDIT_TOKEN_HEADER),
) -> TokenRotationResponse:
    """
    Issue a new bearer token for a credit account and revoke the presented one.

    Tokens used to be permanent, so one that leaked (a log, a shared script)
    spent the account's balance for good (#380). Present the current token in
    `X-Bandwidth-Credit-Token`; the response carries its replacement and the old
    one stops working immediately. If someone else rotated it first, a paid
    top-up with `rotate_token=true` takes the account back.
    """
    address = bandwidth_credit_manager.resolve_token(x_bandwidth_credit_token or "")
    if not address:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CREDIT_TOKEN",
                    "message": "Unknown or revoked bandwidth credit token."},
        )
    try:
        token = bandwidth_credit_manager.issue_token(address, rotate=True)
    except Exception as e:
        logger.error(f"Credit token rotation for {address[:10]}… could not be saved: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "TOKEN_ROTATION_FAILED",
                    "message": "The token could not be rotated; the current token is unchanged. Try again later."},
        )
    logger.info(f"Credit token rotated for {address[:10]}… from {get_client_ip(request)}")
    return TokenRotationResponse(address=address, token=token)


@router.post(
    "/",
    response_model=ChunkUploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Forward a pre-stamped chunk to Swarm",
)
async def upload_chunk(
    request: Request,
    deferred: bool = Query(
        default=False,
        description="Deferred upload (local first, async sync). Default false = direct upload.",
    ),
    swarm_postage_stamp: Optional[str] = Header(
        default=None,
        alias="Swarm-Postage-Stamp",
        description="Hex-encoded 113-byte marshaled postage stamp signed by the chunk's batch owner.",
    ),
    credit_token: Optional[str] = Header(
        default=None,
        alias=CREDIT_TOKEN_HEADER,
        description="Bearer bandwidth-credit token from POST /api/v1/chunks/credit (required when billing is on).",
    ),
) -> ChunkUploadResponse:
    """
    Forward a single client-supplied **pre-stamped** chunk to the Swarm network.

    The client owns the postage batch and stamps the chunk locally; the gateway is a
    thin forwarder. Send the raw chunk as the request body (`application/octet-stream`)
    and the marshaled stamp in the `Swarm-Postage-Stamp` header. The gateway does NOT
    verify the stamp signature — the Bee node does.

    When x402 billing is enabled, the upload spends prepaid bandwidth credit: present the
    bearer token from `POST /api/v1/chunks/credit` in the `X-Bandwidth-Credit-Token`
    header. The chunk's byte length is debited from the token's balance.
    """
    # Feature toggle: behave as if the route does not exist when disabled.
    if not settings.CHUNK_UPLOAD_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Chunk upload is not enabled on this gateway.",
        )

    if not swarm_postage_stamp:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "MISSING_STAMP",
                "message": "The Swarm-Postage-Stamp header is required for chunk uploads.",
            },
        )

    stamp = _validate_marshaled_stamp(swarm_postage_stamp)

    # Size first, before the body is buffered and before any credit or quota
    # is touched (#696).
    max_bytes = settings.CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST
    chunk_bytes = await _read_chunk_body(request, max_bytes)
    if not chunk_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "EMPTY_CHUNK", "message": "Request body (the chunk) must not be empty."},
        )

    chunk_len = len(chunk_bytes)

    # --- Billing (when x402 is enabled) ---
    # The chunk upload carries no per-request x402 payment. Two paths:
    #   free  (X-Payment-Mode: free) -> debit a per-IP daily byte quota
    #   paid  (default)              -> debit prepaid credit via the bearer token
    billing_address: Optional[str] = None  # paid (credit) path
    free_ip: Optional[str] = None          # free-tier path
    bytes_charged: Optional[int] = None
    credit_balance: Optional[int] = None

    if settings.X402_ENABLED:
        from app.x402.middleware import is_free_tier_opt_in

        if is_free_tier_opt_in(request):
            if not settings.CHUNK_UPLOAD_FREE_TIER_ENABLED:
                raise HTTPException(
                    status_code=402,
                    detail={
                        "code": "FREE_TIER_DISABLED",
                        "message": "Free-tier chunk uploads are disabled. Top up bandwidth credit instead.",
                        "payment_info": _topup_info(),
                    },
                )
            free_ip = get_client_key(request)
            daily_limit = settings.CHUNK_UPLOAD_FREE_TIER_MB_PER_DAY * BYTES_PER_MB
            allowed, remaining = free_tier_tracker.try_consume(free_ip, chunk_len, daily_limit)
            if not allowed:
                raise HTTPException(
                    status_code=429,
                    detail={
                        "code": "FREE_QUOTA_EXCEEDED",
                        "message": (
                            f"Free-tier daily quota exhausted ({remaining} bytes left, need {chunk_len}). "
                            "Top up bandwidth credit for higher limits."
                        ),
                        "remaining_bytes": remaining,
                        "payment_info": _topup_info(),
                    },
                )
            bytes_charged = chunk_len
        else:
            if not credit_token:
                raise HTTPException(
                    status_code=402,
                    detail={
                        "code": "CREDIT_REQUIRED",
                        "message": "A bandwidth credit token is required. Top up first, or use X-Payment-Mode: free.",
                        "payment_info": _topup_info(),
                    },
                )
            billing_address = bandwidth_credit_manager.resolve_token(credit_token)
            if not billing_address:
                raise HTTPException(
                    status_code=402,
                    detail={
                        "code": "INVALID_CREDIT_TOKEN",
                        "message": (
                            "The bandwidth credit token is unknown or has been rotated. "
                            "If you did not rotate it, top up with rotate_token=true to take "
                            "the account back with a new token."
                        ),
                        "payment_info": _topup_info(),
                    },
                )
            ok, remaining = bandwidth_credit_manager.debit(billing_address, chunk_len)
            if not ok:
                raise HTTPException(
                    status_code=402,
                    detail={
                        "code": "INSUFFICIENT_CREDIT",
                        "message": f"Insufficient bandwidth credit ({remaining} bytes left, need {chunk_len}).",
                        "balance_bytes": remaining,
                        "payment_info": _topup_info(),
                    },
                )
            bytes_charged = chunk_len
            credit_balance = remaining

    # Billing mode for metrics: free / paid (credit) / none (billing disabled).
    mode = "free" if free_ip else ("paid" if billing_address else "none")

    # --- Forward the chunk to Bee. Refund the debit if forwarding fails. ---
    try:
        reference = await upload_chunk_to_swarm(chunk_bytes, stamp, deferred=deferred)
    except (httpx2.HTTPError, ValueError) as e:
        # Refund: the upload never landed, so the client shouldn't be charged.
        if billing_address is not None:
            bandwidth_credit_manager.credit(billing_address, chunk_len)
        if free_ip is not None:
            free_tier_tracker.refund(free_ip, chunk_len)
        chunk_uploads_total.labels(status="error", mode=mode).inc()
        if isinstance(e, httpx2.HTTPError):
            logger.error(f"Failed to forward chunk to Swarm API: {exc_text(e)}")
            # Bee 2.8.4+ refused the direct upload, or Bee took the chunk and
            # did not answer in time (#816).
            if is_bee_could_not_sync(e):
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                    detail=upload_sync_failed_detail(deferred))
            if is_upload_read_timeout(e):
                raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                                    detail=upload_timeout_detail(CHUNK_UPLOAD_TIMEOUT_SECONDS, deferred))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not forward the chunk. The Bee node may be unavailable or the stamp invalid.",
            )
        logger.error(f"Invalid response from Swarm API during chunk upload: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Invalid response from Swarm API. Please try again.",
        )

    # Billed for good: the debit or quota use stands, with no refund to come.
    # The rate limiter gives back the slot it reserved for an exempted upload
    # only when this is set; refusals, refunded Bee failures, errors and
    # cancellations keep it (#696).
    if bytes_charged is not None:
        request.state.chunk_billed = True

    chunk_uploads_total.labels(status="success", mode=mode).inc()
    chunk_upload_bytes_total.inc(chunk_len)

    if billing_address is not None:
        log_audit_event(
            event_type=AuditEventType.CREDIT_DEBITED,
            data={"bytes": bytes_charged, "balance_bytes": credit_balance, "reference": reference},
            wallet_address=billing_address,
        )

    return ChunkUploadResponse(
        reference=reference,
        bytes_charged=bytes_charged,
        credit_balance_bytes=credit_balance,
    )
