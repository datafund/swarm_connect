# app/x402/middleware.py
"""
FastAPI middleware for x402 post-response processing.

This module provides HTTP middleware that handles post-response work:
1. Settles payments via facilitator after successful responses
2. Adds X-PAYMENT-RESPONSE and rate limit headers

Pre-request payment verification is handled by the dependency
(app/x402/dependency.py) which runs after FastAPI validation,
ensuring malformed requests get 422 errors instead of 402.

The x402 v1 types and the facilitator client are the gateway's own
(models_v1.py, facilitator_client.py, #604).
"""
import base64
import json
import re
import asyncio
import logging
from typing import Callable, Optional

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from app.x402.models_v1 import PaymentRequirements, PaymentPayload, SettleResponse
from app.x402.facilitator_client import FacilitatorClient
from app.x402.encoding import safe_base64_decode, safe_base64_encode

from app.core.config import settings
from app.core.log_text import audit_text, one_line
from app.core.support import report_advice
from app.x402.ratelimit import get_rate_limit_headers
from app.x402.networks import to_caip2, to_v1
from app.services.metrics import x402_settlements_total

logger = logging.getLogger(__name__)

# x402 protocol constants
X402_VERSION = 1
# One definition, with the v2 header, in app/x402/payment_headers.py (#600).
from app.x402.payment_headers import X_PAYMENT_HEADER, paid_version, paid_version_label  # noqa: E402,F401
X_PAYMENT_RESPONSE_HEADER = "X-PAYMENT-RESPONSE"
X_PAYMENT_MODE_HEADER = "X-Payment-Mode"


def is_free_tier_opt_in(request) -> bool:
    """Whether the caller asked for the free tier.

    Responses have always echoed "free-tier", and clients reasonably send back
    what they were shown, so it is accepted alongside "free" (#385). One
    function so every route that reads the header agrees.
    """
    return request.headers.get(X_PAYMENT_MODE_HEADER, "").strip().lower() in ("free", "free-tier")

# USDC contract addresses by network, keyed by CAIP-2 id (#599). Look a
# configured X402_NETWORK up through app.x402.networks.to_caip2, which accepts
# the v1 name as well.
USDC_ADDRESSES = {
    "eip155:8453": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",   # base
    "eip155:84532": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",  # base-sepolia
}

# USDC token metadata for EIP-3009 signing, advertised in the 402's `extra`.
# Clients and facilitators build the EIP-712 domain (name, version, chainId,
# verifyingContract) from it, so "name" and "version" MUST be exactly what the
# token contract reports, or every signature fails verification.
# The name is NOT the same on every network: Base mainnet USDC reports
# name() = "USD Coin", Base Sepolia USDC reports name() = "USDC" (#467, #60).
# tests/test_x402_middleware.py pins each network's resulting DOMAIN_SEPARATOR
# to the value read from the chain.
USDC_TOKEN_METADATA = {
    "eip155:8453": {  # base
        "name": "USD Coin",  # name() of 0x8335...2913 on chain 8453
        "version": "2",
    },
    "eip155:84532": {  # base-sepolia
        "name": "USDC",  # name() of 0x036C...CF7e on chain 84532
        "version": "2",
    },
}

# Protected endpoints configuration
# These endpoints will require x402 payment when X402_ENABLED=true
PROTECTED_ENDPOINTS = [
    ("POST", "/api/v1/stamps/"),
    # Stamp top-up spends the gateway's BZZ exactly like a purchase (#350). The
    # only PATCH route under /stamps/ is /{id}/extend.
    ("PATCH", "/api/v1/stamps/"),
    ("POST", "/api/v1/data/"),
    ("POST", "/api/v1/data/manifest"),
    # Bandwidth credit top-up is paid per-request. The chunk upload itself
    # (POST /api/v1/chunks/) is NOT listed here — it spends prepaid credit via a
    # bearer token rather than a per-request payment.
    ("POST", "/api/v1/chunks/credit"),
    # Pool acquire is priced here so a caller CAN pay for it, but the router
    # attaches settle_payment_if_offered rather than require_x402_payment:
    # payment is optional, and a caller presenting none falls through to the
    # daily per-origin allowance instead of receiving a 402.
    ("POST", "/api/v1/pool/acquire"),
]


def is_protected_endpoint(method: str, path: str) -> bool:
    """Check if the request matches a protected endpoint."""
    for protected_method, protected_path in PROTECTED_ENDPOINTS:
        if method == protected_method and path.rstrip("/").startswith(protected_path.rstrip("/")):
            return True
    return False


# Single implementation in app/core/client_ip. Re-exported here because
# callers and tests import it from this module. Both copies used to take the
# FIRST X-Forwarded-For entry, which is the one furthest from us and is
# caller-controlled if any proxy appends rather than replaces.
from app.core.client_ip import get_client_ip  # noqa: F401,E402


def public_url(request: Request) -> str:
    """The URL the caller used, as seen from outside the reverse proxy.

    Behind Caddy the gateway receives plain HTTP, so `request.url` reads
    `http://...` and a 402's `resource` named a URL the client never called
    (#385). Caddy sets X-Forwarded-Proto and passes the original Host through;
    the proto is honoured only when TRUSTED_PROXY_HOPS says a proxy is there,
    because without one any caller could set it.

    Uvicorn's --proxy-headers would do this too, but it also rewrites the
    client address from X-Forwarded-For, which app.core.client_ip already
    interprets by its own rules.
    """
    url = request.url
    if int(settings.TRUSTED_PROXY_HOPS) > 0:
        proto = request.headers.get("X-Forwarded-Proto", "").split(",")[-1].strip().lower()
        if proto in ("http", "https"):
            url = url.replace(scheme=proto)
    return str(url)


def create_payment_requirements(
    request: Request,
    price_usd: float,
    description: str = "Gateway operation"
) -> PaymentRequirements:
    """
    Create PaymentRequirements for x402 402 response.

    Args:
        request: The incoming request
        price_usd: Price in USD (will be converted to USDC smallest units)
        description: Description of the resource/operation

    Returns:
        PaymentRequirements object for the x402 response
    """
    # X402_NETWORK may be a v1 name or a CAIP-2 id (#599). The tables are keyed
    # by CAIP-2; the requirements are v1, so they carry the v1 name.
    configured = settings.X402_NETWORK
    network = to_v1(configured)
    pay_to = settings.X402_PAY_TO_ADDRESS

    if not pay_to:
        logger.warning("X402_PAY_TO_ADDRESS not configured")
        pay_to = "0x0000000000000000000000000000000000000000"

    # USDC has 6 decimals, so $1.00 = 1,000,000 smallest units
    # Convert USD to USDC smallest units (string format for x402). Rounded, not
    # truncated: 0.01605 * 1e6 is 16049.999... in floating point.
    amount_usdc = round(price_usd * 1_000_000)

    # USDC address and EIP-712 domain for the configured network. No fallback:
    # an unknown network used to get the Base Sepolia asset silently (#370);
    # validate_x402_config() now refuses to start with one.
    asset = USDC_ADDRESSES[to_caip2(configured)]
    token_metadata = USDC_TOKEN_METADATA[to_caip2(configured)]

    resource = public_url(request)

    return PaymentRequirements(
        scheme="exact",
        network=network,
        max_amount_required=str(amount_usdc),
        resource=resource,
        description=description,
        mime_type="application/json",
        pay_to=pay_to,
        max_timeout_seconds=300,  # 5 minutes
        asset=asset,
        extra=token_metadata
    )


def create_402_response(
    payment_requirements: PaymentRequirements,
    error_message: str = "Payment required",
    free_tier_info: Optional[dict] = None
) -> JSONResponse:
    """
    Create an HTTP 402 Payment Required response.

    Args:
        payment_requirements: The payment requirements to include
        error_message: Error message for the response
        free_tier_info: Optional free tier information to include

    Returns:
        JSONResponse with 402 status and payment details
    """
    response_body = {
        "x402Version": X402_VERSION,
        "error": error_message,
        "accepts": [payment_requirements.model_dump(by_alias=True)]
    }

    # Include free tier info if available
    if free_tier_info and free_tier_info.get("available"):
        response_body["freeTier"] = free_tier_info

    headers = {"Content-Type": "application/json"}
    # With x402 v2 enabled, the PAYMENT-REQUIRED header too, and with "2"
    # alone the body as its JSON copy (#608).
    from app.x402.advertise_v2 import PAYMENT_REQUIRED_HEADER, advertise
    response_body, advertised = advertise(response_body)
    if advertised is not None:
        headers[PAYMENT_REQUIRED_HEADER] = advertised
    return JSONResponse(
        status_code=402,
        content=response_body,
        headers=headers
    )


# Fields that identify what a paid request delivered. Never the credit token:
# it is a bearer secret.
_RESOURCE_FIELDS = ("batchID", "batch_id", "reference", "credited_bytes")


def _task_is_being_cancelled() -> bool:
    """Whether this request's own task is being cancelled.

    Tells a cancellation of this task (which must be re-raised, or the task
    would keep running) from an inner CancelledError, such as a cancelled
    facilitator call (which gets the structured 502). The outcome is recorded
    either way (settlement_interrupted).
    """
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def _settlement_unknown_response(request: Request) -> JSONResponse:
    """502 PAYMENT_SETTLEMENT_UNKNOWN: the work ran, the facilitator did not answer.

    Fields at the top level (as first documented) and under `detail`, like
    every other payment-settlement error (#553).
    """
    from app.x402.settlement import OUTCOME_UNKNOWN_HEADERS, outcome_unknown_advice, request_nonce
    body = {
        "code": "PAYMENT_SETTLEMENT_UNKNOWN",
        "message": ("The request was processed, but the payment facilitator did not answer, so "
                    "it is unknown whether the payment was collected. The result is withheld. "
                    + outcome_unknown_advice()),
        "nonce": request_nonce(request),
        "x402_status": "settlement_unknown",
    }
    return JSONResponse(status_code=502, content={"detail": dict(body), **body},
                        headers=dict(OUTCOME_UNKNOWN_HEADERS))


def _log_delivery(request: Request, settlement, body: bytes, client_ip: str, payer: Optional[str]) -> None:
    """One audit line linking a settlement to what it paid for (#375).

    With payment_settled (the transaction) and this (the delivered resource),
    a "paid but got nothing" question can be answered from the audit log.
    """
    from app.x402.audit import AuditEventType, log_audit_event
    from app.x402.settlement import request_nonce
    resource = {}
    # Paid routes answer with small JSON bodies; skip anything else rather than
    # parse a large payload just for the audit line.
    if len(body) <= 64 * 1024 and body[:1] in (b"{", b" "):
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                resource = {k: parsed[k] for k in _RESOURCE_FIELDS if k in parsed}
        except Exception:
            pass
    requirements = getattr(request.state, "x402_requirements", None)
    log_audit_event(
        event_type=AuditEventType.PAYMENT_DELIVERED,
        data={
            "transaction_hash": getattr(settlement, "transaction", None),
            "method": request.method,
            "path": request.url.path,
            "amount": getattr(requirements, "max_amount_required", None),
            "network": to_v1(settings.X402_NETWORK),
            "resource": resource,
            "nonce": request_nonce(request),
            "x402_version": paid_version(request),
        },
        client_ip=client_ip,
        wallet_address=payer,
    )


async def _spec_shaped_402(response: Response) -> Response:
    """Put an x402 Payment Required body at the top level, as x402 v1 specifies.

    The dependency raises HTTPException(402, detail=body), which FastAPI
    serialises as {"detail": body}. Standard x402 clients read x402Version,
    accepts and error from the top level and cannot pay a nested body (#372).
    The same body is kept under "detail" as well, so clients written against
    the old shape keep working; that copy is deprecated. The error envelope's
    top-level `code` and `message` (#381) stay as well.

    With x402 v2 enabled, a body with offers also gets the PAYMENT-REQUIRED
    header, built from those offers, and with "2" alone the body is the JSON
    copy of that v2 Payment Required (app/x402/advertise_v2.py, #608, D10).
    Every x402 402 with an offer leaves through here.
    """
    raw = b""
    async for chunk in response.body_iterator:
        raw += chunk
    try:
        parsed = json.loads(raw)
        detail = parsed.get("detail")
    except Exception:
        parsed, detail = {}, None
    advertised = None
    if isinstance(detail, dict) and "x402Version" in detail and "accepts" in detail:
        from app.x402.advertise_v2 import advertise
        detail, advertised = advertise(detail)
        envelope = {k: parsed[k] for k in ("code", "message") if k in parsed}
        out = JSONResponse(status_code=402, content={**detail, **envelope, "detail": detail})
    else:
        out = Response(content=raw, status_code=402, media_type=response.media_type)
    # Keep every original header (repeated ones included) except those that
    # describe the old body.
    out.raw_headers = [
        (k, v) for k, v in response.raw_headers if k.lower() not in (b"content-length", b"content-type")
    ] + [(k, v) for k, v in out.raw_headers if k.lower() in (b"content-length", b"content-type")]
    if advertised is not None:
        out.raw_headers.append((b"payment-required", advertised.encode("ascii")))
    return out


def decode_payment_header(header_value: str) -> Optional[PaymentPayload]:
    """
    Decode the X-PAYMENT header into a PaymentPayload.

    Args:
        header_value: Base64-encoded payment payload

    Returns:
        PaymentPayload if successfully decoded, None otherwise
    """
    try:
        # Decode base64 - safe_base64_decode returns str, not bytes
        decoded_str = safe_base64_decode(header_value)
        if decoded_str is None:
            logger.warning("Failed to decode X-PAYMENT header: invalid base64")
            return None

        # Parse JSON
        payload_dict = json.loads(decoded_str)

        # Validate and create PaymentPayload
        return PaymentPayload.model_validate(payload_dict)

    except json.JSONDecodeError as e:
        logger.warning(f"Failed to parse X-PAYMENT header JSON: {e}")
        return None
    except Exception as e:
        logger.warning(f"Failed to decode X-PAYMENT header: {e}")
        return None


def checked_v1_receipt(fields, verified_payer: Optional[str]) -> dict:
    """The X-PAYMENT-RESPONSE fields to send for a v1 settle answer (#651).

    `fields` holds the answer by its JSON names. A valid answer is returned
    as it came, so it is encoded byte for byte as before (the #599 goldens).
    Anything else is treated as settlement.checked_settlement treats an
    unusable `transaction`, so no facilitator text of any size or type
    reaches the header, or the Idempotency-Key store that keeps it
    (`transaction` itself is checked by checked_settlement on every settle
    path, and by recheck_stored_v1_receipt for a stored receipt):
    - network: kept if None or a known x402 network, else the configured one;
    - payer: kept if None or a 0x address, else `verified_payer` (None if
      that is not one either);
    - errorReason: kept if None or a short machine code (the #576 grammar,
      settlement.public_facilitator_reason), else None.
    """
    from app.x402.settlement import public_facilitator_reason
    network, payer, reason = fields.get("network"), fields.get("payer"), fields.get("errorReason")
    if not (network is None or (isinstance(network, str) and to_caip2(network) is not None)):
        network = to_v1(settings.X402_NETWORK)
    if not (payer is None or (isinstance(payer, str) and _STRICT_ADDRESS.match(payer))):
        payer = verified_payer if isinstance(verified_payer, str) and _STRICT_ADDRESS.match(verified_payer) else None
    if not (reason is None or public_facilitator_reason(reason) == reason):
        reason = None
    success = fields.get("success")
    return {"success": success if isinstance(success, bool) else bool(success),
            "errorReason": reason, "transaction": fields.get("transaction"), "network": network, "payer": payer}


def _encode_v1_receipt(fields: dict) -> str:
    return safe_base64_encode(json.dumps(fields).encode("utf-8"))


def encode_payment_response(settle_response: SettleResponse, request=None) -> str:
    """
    Encode a settlement response for the X-PAYMENT-RESPONSE header.

    The facilitator's fields are checked first (checked_v1_receipt, #651);
    an unusable payer is replaced by the request's verified payer.

    Args:
        settle_response: The settlement response from the facilitator
        request: The paid request, for its verified payer (optional)

    Returns:
        Base64-encoded JSON string
    """
    fields = {name: getattr(settle_response, attr, None) for name, attr in (
        ("success", "success"), ("errorReason", "error_reason"), ("transaction", "transaction"),
        ("network", "network"), ("payer", "payer"))}
    return _encode_v1_receipt(checked_v1_receipt(fields, _receipt_payer(request) if request is not None else None))


def recheck_stored_v1_receipt(value, verified_payer: Optional[str]) -> Optional[str]:
    """A stored X-PAYMENT-RESPONSE checked again for an Idempotency-Key
    replay (#651): an entry written before the check holds the facilitator's
    answer unchecked. None if it cannot be read as a JSON object; the caller
    then keeps its earlier rule for stored headers (printable ASCII only)."""
    try:
        fields = json.loads(base64.b64decode(value, validate=True).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(fields, dict):
        return None
    from app.x402.settlement import valid_transaction
    tx = fields.get("transaction")
    if not (tx is None or tx == "" or valid_transaction(tx) is not None):
        fields["transaction"] = None
    return _encode_v1_receipt(checked_v1_receipt(fields, verified_payer))


_STRICT_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}\Z")


def _receipt_payer(request) -> Optional[str]:
    """The payer for the receipt: the verified payer if it is an address, else
    the signed authorization's `from` (checked before verify, v2_payment).

    Since #647 the verified payer is stored canonical (lowercase), and is the
    signer's wallet: then the signer's own spelling is returned, so the client
    gets back the address it signed with, checksum case included."""
    state = getattr(request, "state", None)
    payer = getattr(state, "x402_payer", None)
    try:
        signer = getattr(state, "x402_payment").exact_payload.authorization.from_
    except Exception:
        try:    # a v1 payment (#651)
            signer = getattr(state, "x402_payment").payload.authorization.from_
        except Exception:
            signer = None
    signer = signer if isinstance(signer, str) and _STRICT_ADDRESS.match(signer) else None
    if isinstance(payer, str) and _STRICT_ADDRESS.match(payer):
        return signer if signer is not None and signer.lower() == payer.lower() else payer
    return signer


def encode_payment_response_v2(settlement, request) -> Optional[str]:
    """The PAYMENT-RESPONSE header for a successful x402 v2 settlement (#607), or None.

    The receipt is the gateway's, not the facilitator's answer passed on:
    success true; transaction the checked value (settlement.checked_settlement,
    "" when unknown); network and amount from the gateway's own v2 offer for
    this request; payer the verified payer if it is an address, else the
    signed authorization's `from`. Nothing else, so no facilitator text
    (errorReason, extra, extensions, another network, payer or amount)
    reaches the client. If that cannot be encoded, a minimal receipt
    (success, transaction, network); if not even that, None, and the answer
    goes out without the header. Never raises: this runs after settlement,
    so a failure here must not turn a delivered, paid result into a 500.
    """
    from app.x402 import codec_v2
    from app.x402.models_v2 import SettleResponseV2
    from app.x402.settlement import valid_transaction
    try:
        offer = getattr(request.state, "x402_requirements_v2", None)
        network = getattr(offer, "network", None) or to_caip2(settings.X402_NETWORK)
        amount = getattr(offer, "amount", None)
        transaction = valid_transaction(getattr(settlement, "transaction", None)) or ""
        payer = _receipt_payer(request)
    except Exception as e:
        logger.error(f"x402: v2 receipt could not be built: {type(e).__name__}")
        return None
    full = {"success": True, "transaction": transaction, "network": network, "payer": payer, "amount": amount}
    for data in (full, {"success": True, "transaction": transaction, "network": network}):
        try:
            receipt = SettleResponseV2(**{k: v for k, v in data.items() if v is not None})
            return codec_v2.encode_payment_response(receipt)
        except Exception as e:
            logger.error(f"x402: PAYMENT-RESPONSE with {len(data)} fields could not be encoded "
                         f"({type(e).__name__}); trying fewer")
    return None


class X402Middleware(BaseHTTPMiddleware):
    """
    x402 post-response middleware for FastAPI.

    Also returns x402 Payment Required bodies at the top level, as x402 v1
    specifies (see _spec_shaped_402).

    Handles post-response processing only:
    - Settles payments via facilitator after successful responses
    - Adds X-PAYMENT-RESPONSE header with settlement proof
    - Adds rate limit headers for free-tier requests

    Pre-request payment verification is handled by the x402 dependency
    (app/x402/dependency.py), which stores state on request.state:
    - request.state.x402_mode: "free-tier" | "paid"
    - request.state.x402_payment: PaymentPayload (paid mode)
    - request.state.x402_requirements: PaymentRequirements (paid mode)
    - request.state.x402_rate_limit_stats: dict (free-tier mode)

    When X402_ENABLED=false, all requests pass through unchanged.
    """

    def __init__(self, app, facilitator_client: Optional[FacilitatorClient] = None):
        super().__init__(app)
        self._facilitator_client = facilitator_client

    @property
    def facilitator_client(self) -> FacilitatorClient:
        """The shared, authenticated facilitator client (app/x402/facilitator.py)."""
        if self._facilitator_client is None:
            from app.x402.facilitator import get_facilitator_client
            return get_facilitator_client()
        return self._facilitator_client

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Response]
    ) -> Response:
        """
        Post-response processing for x402 payments.

        Flow:
        1. Pass request through to FastAPI (validation + dependency + endpoint)
        2. Check request.state for x402 mode set by the dependency
        3. For free-tier: add rate limit headers
        4. For paid: settle payment and add X-PAYMENT-RESPONSE header
        """
        # Skip if x402 is disabled
        if not settings.X402_ENABLED:
            return await call_next(request)

        # Let the request through — the dependency handles pre-request checks
        from app.x402.idempotency import IdempotentReplay, finish_idempotent_request
        try:
            response = await call_next(request)
        except IdempotentReplay as replay:
            # A repeat of a completed paid request (idempotency.py): the stored
            # response, and nothing settled.
            return replay.response
        except BaseException as exc:
            # Also on cancellation (client gone), so the key is not left
            # blocked as in progress. A key whose payment already settled stays
            # taken (idempotency.py), so a retry is not charged again.
            finish_idempotent_request(request, None)
            if not isinstance(exc, Exception) or getattr(request.state, "x402_mode", None) != "paid":
                raise
            return self._paid_request_crashed(request)

        # Check what the dependency decided
        x402_mode = getattr(request.state, 'x402_mode', None)

        if x402_mode is None and response.status_code == 402:
            return await _spec_shaped_402(response)

        if x402_mode == "free-tier":
            # Add rate limit headers for free-tier responses
            stats = getattr(request.state, 'x402_rate_limit_stats', {})

            body = b""
            async for chunk in response.body_iterator:
                body += chunk

            new_response = Response(
                content=body,
                status_code=response.status_code,
                headers=dict(response.headers),
                media_type=response.media_type
            )
            for header, value in get_rate_limit_headers(stats).items():
                new_response.headers[header] = value
            new_response.headers["X-Payment-Mode"] = "free-tier"

            return new_response

        if x402_mode == "paid":
            try:
                out = await self._finish_paid(request, response)
            except BaseException as exc:
                finish_idempotent_request(request, None)
                # An inner CancelledError at the fallback settle point (the
                # facilitator call was cancelled, this task was not): still a
                # response to send, the structured unknown outcome (#553). A
                # cancellation of this task itself is re-raised.
                from app.x402.settlement import AFTER_WORK
                if (getattr(request.state, "x402_settlement_interrupted", None) == AFTER_WORK
                        and not _task_is_being_cancelled()):
                    return _settlement_unknown_response(request)
                raise
            # Stores a 2xx result for the request's Idempotency-Key, if any.
            finish_idempotent_request(request, out)
            return out

        return response

    async def _finish_paid(self, request: Request, response: Response) -> Response:
        """Settle what the handler did not, and never deliver an unpaid result.

        Paid handlers settle through settle_payment() before their irreversible
        step (settlement.py), so normally this only attaches the settlement
        headers. It settles here only for a paid route that has no settle point
        of its own, and then checks the result: SettleResponse reports failure
        with success=False rather than an exception (#355).
        """
        from app.x402.settlement import (AFTER_WORK, OUTCOME_UNKNOWN_HEADERS,
                                         outcome_unknown, outcome_unknown_refusal, replay_guard,
                                         request_nonce, valid_transaction)
        from app.x402.audit import log_payment_failed, log_payment_settled

        settlement = getattr(request.state, "x402_settlement", None)
        ok = 200 <= response.status_code < 300
        payer = getattr(request.state, "x402_payer", None)
        client_ip = get_client_ip(request)

        if settlement is None and not ok:
            # Nothing delivered and nothing collected: let the same signed
            # authorization be retried.
            replay_guard.release(getattr(request.state, "x402_auth_key", None))
            if response.status_code == 402:
                return await _spec_shaped_402(response)
            return response

        if settlement is None:
            payment_payload = getattr(request.state, "x402_payment", None)
            payment_requirements = getattr(request.state, "x402_requirements", None)
            unknown_outcome = False
            unknown_transaction = None
            # The log line's form of `failure` (#649): the facilitator's own
            # text escaped and cut on its own, so the cut never eats it all.
            logged_failure = None
            # The audit record's form of `failure` (#741): facilitator text
            # escaped and cut at 2000; `failure` stays raw for the answer.
            audited_failure = None
            auth_key = getattr(request.state, "x402_auth_key", None)
            # The Bee call gate must never answer for this request with
            # "nothing was charged" from here on (#588).
            from app.services.bee_gate import mark_payment_attempted
            mark_payment_attempted()
            # Write-ahead, AFTER_WORK: the work has run (#553). If it cannot be
            # written, do not settle: the result is withheld, nothing charged,
            # and the authorization released for a retry.
            prior, recorded, gen = await outcome_unknown.abegin_settlement(auth_key, AFTER_WORK,
                                                                           version=paid_version(request))
            if not recorded:
                from app.x402.settlement import (payment_state_unavailable_detail,
                                                 settlement_in_progress_refusal)
                if outcome_unknown.in_flight(auth_key):
                    refusal = settlement_in_progress_refusal(auth_key, request, work_ran=True)
                    d = refusal.detail
                    return JSONResponse(status_code=409, headers=refusal.headers,
                                        content={"detail": d, "code": d["code"], "message": d["message"]})
                replay_guard.release(auth_key)
                detail = payment_state_unavailable_detail(work_ran=True)
                return JSONResponse(status_code=503, content={"detail": detail, **detail},
                                    headers={"Retry-After": "60"})
            from app.x402.idempotency import arecord_settling, settlement_refused
            try:
                settling_recorded = await arecord_settling(request)
            except BaseException:
                outcome_unknown.give_up(auth_key, gen)
                raise
            if not settling_recorded:
                from app.x402.settlement import payment_state_unavailable_detail
                outcome_unknown.give_up(auth_key, gen)
                replay_guard.release(auth_key)
                detail = payment_state_unavailable_detail(work_ran=True)
                return JSONResponse(status_code=503, content={"detail": detail, **detail},
                                    headers={"Retry-After": "60"})
            outcome_unknown.mark_asked(auth_key, gen)
            try:
                from app.x402.settlement import (checked_settlement, facilitator_requirements,
                                                 settle_refusal_is_definite)
                settlement = checked_settlement(await self.facilitator_client.settle(
                    payment=payment_payload,
                    payment_requirements=facilitator_requirements(request),
                ))
                failure = None if settlement.success else (settlement.error_reason or "unknown")
                if failure is not None and not settle_refusal_is_definite(
                        settlement.error_reason, getattr(settlement, "transaction", None)):
                    # Not a refusal known to be decided before anything was
                    # sent (#660, settlement.settle_refusal_is_definite, the
                    # classifier settle_payment uses too): the unknown-outcome
                    # path below, exactly as for an exception.
                    outcome_unknown.release(auth_key)    # an unknown outcome now
                    logged_failure = (f"facilitator reported {one_line(failure, quote=True)} "
                                      f"(the transaction may have been sent)")
                    audited_failure = (f"facilitator reported {audit_text(failure)} "
                                       f"(the transaction may have been sent)")
                    failure = f"facilitator reported {failure} (the transaction may have been sent)"
                    unknown_transaction = valid_transaction(getattr(settlement, "transaction", None))
                    unknown_outcome = True
            except Exception as e:
                outcome_unknown.release(auth_key)    # an unknown outcome now
                # A ValidationError quotes the facilitator's answer (#649).
                logger.error(f"x402: Payment settlement failed: {one_line(f'{type(e).__name__}: {e}')}",
                             exc_info=True)
                failure = f"{type(e).__name__}"
                unknown_outcome = True
            except BaseException as e:
                # Interrupted (CancelledError) after the work ran: recorded as
                # AFTER_WORK, then re-raised; no response can be sent (#553).
                outcome_unknown.release(auth_key)
                from app.x402.settlement import settlement_interrupted
                settlement_interrupted(request, AFTER_WORK, e)
                raise
            # A definite answer stays in flight until its resolution is written
            # (aresolve releases it): a duplicate in between is "in progress".
            if failure is not None:
                # Escaped and cut to one line (#649), as settle_payment logs it:
                # since #660 an unknown outcome can carry a facilitator's
                # multi-line text, and a definite refusal can come with CR/LF
                # around its code. The audit record has it escaped and cut at
                # 2000 characters (#741).
                tx_note = f" (tx={unknown_transaction})" if unknown_transaction is not None else ""
                logger.error(f"x402: settlement failed after delivery on {request.url.path}: "
                             f"{logged_failure or one_line(failure, quote=True)}{tx_note}")
                if unknown_outcome:
                    # The facilitator may or may not have moved the money: not
                    # a refusal. Same record as settlement.py uses for it. Not
                    # a 402 either (#553): an x402 client pays again on a 402,
                    # and the work has already run. The result stays withheld,
                    # the idempotency entry stays "settling" and the
                    # authorization stays reserved: its nonce may be spent.
                    log_payment_failed(client_ip=client_ip, reason=audited_failure or audit_text(failure),
                                       stage="settle",
                                       wallet_address=payer, nonce=request_nonce(request),
                                       x402_version=paid_version(request), transaction_hash=unknown_transaction)
                    x402_settlements_total.labels(result="error", version=paid_version_label(request)).inc()
                    # The write-ahead entry (AFTER_WORK, on disk) is the record:
                    # the dependency stops any later attempt with it before the
                    # work runs again, also once the reservation has lapsed.
                    return _settlement_unknown_response(request)
                else:
                    settlement_refused(request)
                    log_payment_settled(client_ip=client_ip, payer=payer, transaction_hash=None,
                                        network=to_v1(settings.X402_NETWORK), success=False,
                                        error_reason=audit_text(failure),
                                        nonce=request_nonce(request), x402_version=paid_version(request))
                    remembered = prior is not None
                    x402_settlements_total.labels(
                        result="refused_after_unknown" if remembered else "refused",
                        version=paid_version_label(request)).inc()
                    if not remembered:
                        # Last: records first, then the removal write.
                        await outcome_unknown.aresolve(auth_key, None, settled=False, gen=gen, release=True)
                    if remembered:
                        outcome_unknown.release(auth_key)    # nothing to resolve: the entry stays
                        # An earlier attempt may have spent the nonce: no 402 (#553).
                        # This route's work has now run: the write-ahead already
                        # made the entry AFTER_WORK, so it never runs again.
                        refusal = outcome_unknown_refusal(auth_key, failure, where="settle",
                                                          request=request, work_ran=True)
                        d = refusal.detail
                        return JSONResponse(status_code=refusal.status_code,
                                            content={"detail": d, "code": d["code"], "message": d["message"]},
                                            headers=refusal.headers)
                # The full reason is in the log and the audit record (#576).
                from app.x402.settlement import public_facilitator_reason
                body = {
                    "code": "PAYMENT_SETTLEMENT_FAILED",
                    "message": f"The payment could not be settled ({public_facilitator_reason(failure)}).",
                    "x402_status": "settlement_failed",
                }
                # Top level as first documented, and under `detail` like the rest.
                return JSONResponse(status_code=402, content={"detail": dict(body), **body},
                                    headers={"X-Payment-Mode": "failed"})
            log_payment_settled(client_ip=client_ip, payer=payer,
                                transaction_hash=getattr(settlement, "transaction", None),
                                network=to_v1(settings.X402_NETWORK), success=True, nonce=request_nonce(request),
                                x402_version=paid_version(request))
            from app.x402.idempotency import record_settlement
            record_settlement(request, settlement)
            x402_settlements_total.labels(result="settled", version=paid_version_label(request)).inc()
            # Last: records first, then the removal write (shielded).
            await outcome_unknown.aresolve(auth_key, prior, settled=True, gen=gen, release=True)

        tx_hash = getattr(settlement, "transaction", None) or "unknown"
        if not ok:
            # Paid, but the step after settlement failed. Record it for a
            # refund, and give the caller the transaction to cite.
            logger.error(f"x402: payment {tx_hash} settled but {request.url.path} "
                         f"returned {response.status_code}; refund needed")
            log_payment_failed(client_ip=client_ip,
                               reason=f"HTTP {response.status_code} after settlement; tx={tx_hash}",
                               stage="delivery_after_settlement", wallet_address=payer,
                               nonce=request_nonce(request), x402_version=paid_version(request))
            x402_settlements_total.labels(result="settled_not_delivered", version=paid_version_label(request)).inc()

        body = b""
        async for chunk in response.body_iterator:
            body += chunk
        # 202: accepted, not yet delivered (a stamp purchase Bee has not
        # confirmed, #400). The handler records the delivery when it happens.
        if ok and response.status_code != 202:
            _log_delivery(request, settlement, body, client_ip, payer)
        new_response = Response(
            content=body,
            status_code=response.status_code,
            headers=dict(response.headers),
            media_type=response.media_type,
        )
        # The receipt in the header of the request's version only (D4 in #596).
        if paid_version(request) == 2:
            from app.x402.codec_v2 import PAYMENT_RESPONSE_HEADER
            receipt = encode_payment_response_v2(settlement, request)
            if receipt is not None:
                new_response.headers[PAYMENT_RESPONSE_HEADER] = receipt
        else:
            new_response.headers[X_PAYMENT_RESPONSE_HEADER] = encode_payment_response(settlement, request)
        new_response.headers["X-Payment-Mode"] = "paid"
        new_response.headers["X-Payment-Transaction"] = tx_hash
        if not ok:
            new_response.headers["X-Payment-Status"] = "settled_not_delivered"
        return new_response

    def _paid_request_crashed(self, request: Request) -> Response:
        """A paid request raised instead of responding.

        Before settlement nothing was collected: release the authorization so it
        can be retried. After settlement the payer has paid for nothing: record
        it for a refund and return the transaction to cite.
        """
        from app.x402.settlement import replay_guard, request_nonce
        from app.x402.audit import log_payment_failed

        settlement = getattr(request.state, "x402_settlement", None)
        if settlement is None and getattr(request.state, "x402_settlement_interrupted", None):
            # Settlement was in flight when the request was interrupted: the
            # transfer may have gone through. Not "not charged", and the
            # authorization stays reserved; it is in the unknown-outcome
            # registry (settlement.settlement_interrupted) (#553).
            from app.x402.settlement import OUTCOME_UNKNOWN_HEADERS, settlement_unavailable_detail
            detail = settlement_unavailable_detail(request, interrupted=True)
            return JSONResponse(status_code=502, content={"detail": detail, **detail},
                                headers=dict(OUTCOME_UNKNOWN_HEADERS))
        if settlement is None:
            replay_guard.release(getattr(request.state, "x402_auth_key", None))
            logger.error(f"x402: paid request to {request.url.path} failed before settlement", exc_info=True)
            return JSONResponse(status_code=500, content={"detail": "Internal server error. You were not charged."})

        tx_hash = getattr(settlement, "transaction", None) or "unknown"
        x402_settlements_total.labels(result="settled_not_delivered", version=paid_version_label(request)).inc()
        logger.error(f"x402: payment {tx_hash} settled but {request.url.path} raised; refund needed", exc_info=True)
        log_payment_failed(client_ip=get_client_ip(request),
                           reason=f"exception after settlement; tx={tx_hash}",
                           stage="delivery_after_settlement",
                           wallet_address=getattr(request.state, "x402_payer", None),
                           nonce=request_nonce(request), x402_version=paid_version(request))
        return JSONResponse(
            status_code=500,
            content={
                "code": "DELIVERY_FAILED_AFTER_PAYMENT",
                "message": ("The payment was collected but the request failed before completing. "
                            + report_advice("transaction")),
                "transaction": tx_hash,
                "x402_status": "settled_not_delivered",
            },
            headers={"X-Payment-Transaction": tx_hash, "X-Payment-Status": "settled_not_delivered"},
        )
