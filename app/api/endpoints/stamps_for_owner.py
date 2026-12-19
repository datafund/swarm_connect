# app/api/endpoints/stamps_for_owner.py
"""
Flow B endpoint: create a postage batch owned by an ARBITRARY address.

POST /api/v1/stamps/for-owner — calls PostageStamp.createBatch(owner=...) on Gnosis
via the chain client, so the owner can sign its own stamps off-node. SPENDS the
gateway's Gnosis funds, so it is OFF by default and guarded (#230):
  - master toggle STAMP_PURCHASE_FOR_OTHERS_ENABLED (router 404s when off),
  - owner allow-list (STAMP_FOR_OTHERS_REQUIRE_WHITELIST / _OWNER_WHITELIST),
  - hard caps on depth / BZZ cost / duration — all enforced BEFORE any on-chain spend.

When x402 is enabled (#229) the caller pays for the service via the /api/v1/stamps/
protected prefix; free-tier creation is OFF by default (real BZZ is spent). Before the
on-chain write the gateway's own signer wallet is preflighted (#231) so we never attempt
a createBatch we cannot fund.
"""
import logging

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.x402.settlement import settle_payment
from app.x402.openapi_docs import paid_route_openapi
from app.api.models.stamp import StampForOwnerRequest, StampForOwnerResponse
from app.core.config import settings
from app.services import metrics, swarm_api
from app.services.http_client import exc_text
from app.core.support import report_advice
from app.services.gnosis_chain import (
    GnosisChainError,
    SignerBusy,
    TransactionPending,
    gnosis_chain_client,
)
from app.services.stamp_ownership import stamp_ownership_manager
from app.services.stamp_tracker import record_purchase
from app.x402.audit import log_stamp_purchased
from app.x402.middleware import get_client_ip

logger = logging.getLogger(__name__)
router = APIRouter()

from app.services.swarm_api import PLUR_PER_BZZ  # noqa: F401

# How long a caller refused before payment waits: a batch holds the signer for
# up to 30 s queueing + 120 s receipts, and a stuck transaction longer.
SIGNER_RETRY_AFTER_SECONDS = "60"


def _paid_not_delivered(request: Request, why: str) -> HTTPException:
    """The caller's payment settled and no batch was created (#692).

    The pool's convention for a paid non-delivery (pool.py): the refund
    response with the transaction to cite, and its own count. The x402
    middleware adds the rest, as for any non-2xx after settlement: the
    payment_failed audit event (stage delivery_after_settlement), the
    settled_not_delivered settlement count and the X-Payment-Status header.
    The Idempotency-Key entry stays settled, so a retry with the key is told
    the same and is not charged.
    """
    tx = getattr(getattr(request.state, "x402_settlement", None), "transaction", None) or "unknown"
    logger.error(f"for-owner: PAID NON-DELIVERY: {why} after settlement "
                 f"(payer={getattr(request.state, 'x402_payer', None)}, tx={tx})")
    metrics.for_owner_batches_total.labels(status="settled_not_delivered").inc()
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail={
        "code": "DELIVERY_FAILED_AFTER_PAYMENT",
        "message": ("The payment was collected but the batch could not be created. "
                    + report_advice("transaction")),
        "transaction": tx,
        "x402_status": "settled_not_delivered",
    })


@router.post(
    "/for-owner",
    response_model=StampForOwnerResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a postage batch owned by an external address",
    responses={202: {
        "model": StampForOwnerResponse,
        "description": "createBatch was broadcast but not confirmed in time (`confirmed: false`). "
                       "It is pending and may still mine; check `txHash` on Gnosis before retrying.",
    }},
    openapi_extra=paid_route_openapi([201, 202]),
)
async def create_batch_for_owner(body: StampForOwnerRequest, request: Request) -> StampForOwnerResponse:
    """Create a postage batch on Gnosis owned by `body.owner` (Flow B).

    Guarded by a master toggle, an owner allow-list, and hard caps (depth/BZZ/duration),
    all checked before any on-chain spend. Returns the resulting batchID + txHash.
    """
    if not settings.STAMP_PURCHASE_FOR_OTHERS_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="Buy-batch-for-owner is not enabled on this gateway.")

    owner = body.owner
    depth = body.get_effective_depth()

    # --- caps (#230), before any spend ---
    if depth > settings.STAMP_FOR_OTHERS_MAX_DEPTH:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail={
            "code": "DEPTH_TOO_HIGH", "message": f"depth {depth} exceeds max {settings.STAMP_FOR_OTHERS_MAX_DEPTH}",
            "max_depth": settings.STAMP_FOR_OTHERS_MAX_DEPTH})
    if body.duration_hours > settings.STAMP_FOR_OTHERS_MAX_DURATION_HOURS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail={
            "code": "DURATION_TOO_LONG",
            "message": f"duration {body.duration_hours}h exceeds max {settings.STAMP_FOR_OTHERS_MAX_DURATION_HOURS}h",
            "max_duration_hours": settings.STAMP_FOR_OTHERS_MAX_DURATION_HOURS})

    # --- allow-list (#230) ---
    if settings.STAMP_FOR_OTHERS_REQUIRE_WHITELIST:
        if owner.lower() not in settings.get_stamp_for_others_whitelist():
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={
                "code": "OWNER_NOT_ALLOWLISTED",
                "message": "owner address is not in the allow-list for buy-batch-for-owner"})

    # --- price + cost cap (#230) ---
    try:
        chainstate = await swarm_api.get_chainstate()
        current_price = int(chainstate["currentPrice"])
    except Exception as e:
        logger.error(f"for-owner: failed to read chainstate: {exc_text(e)}")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY,
                            detail="Could not read current price from the Bee node.")

    amount = swarm_api.calculate_stamp_amount(body.duration_hours, current_price)
    total_cost_plur = swarm_api.calculate_stamp_total_cost(amount, depth)
    cost_bzz = total_cost_plur / PLUR_PER_BZZ
    if cost_bzz > settings.STAMP_FOR_OTHERS_MAX_BZZ:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail={
            "code": "COST_TOO_HIGH",
            "message": f"batch cost {cost_bzz:.6f} BZZ exceeds max {settings.STAMP_FOR_OTHERS_MAX_BZZ} BZZ",
            "cost_bzz": round(cost_bzz, 6), "max_bzz": settings.STAMP_FOR_OTHERS_MAX_BZZ})

    # --- x402: free-tier creation is OFF by default (#229), since this spends real BZZ ---
    x402_mode = getattr(request.state, "x402_mode", None)
    payer = getattr(request.state, "x402_payer", None)
    if x402_mode == "free-tier" and not settings.STAMP_FOR_OTHERS_FREE_TIER_ENABLED:
        metrics.for_owner_batches_total.labels(status="payment_required").inc()
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail={
            "code": "FREE_TIER_DISABLED",
            "message": "Buy-batch-for-owner requires payment (free tier disabled); send an X-PAYMENT header."})

    if not gnosis_chain_client.is_configured:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Gnosis chain client is not configured on this gateway.")

    # --- preflight the signer wallet (#231): never attempt a createBatch we can't fund ---
    try:
        pf = await gnosis_chain_client.preflight(required_plur=total_cost_plur)
    except Exception as e:
        logger.error(f"for-owner: signer preflight failed: {exc_text(e)}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Could not read the gateway signer wallet balance.")
    if pf["is_critical"]:
        metrics.for_owner_batches_total.labels(status="insufficient_funds").inc()
        logger.error(f"for-owner: signer wallet cannot fund batch: {pf['warnings']}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail={
            "code": "SIGNER_INSUFFICIENT_FUNDS",
            "message": "Gateway signer wallet has insufficient funds to create this batch.",
            "warnings": pf["warnings"]})

    # --- gateway-wide daily ceiling (#363), charged before the on-chain spend ---
    from app.services.spend_budget import spend_budget_tracker
    from app.core.config import settings as config
    caller = None
    if not (x402_mode == "paid" and config.paid_bypass_is_honoured()):
        # Unpaid (free tier, when enabled) or testnet-paid: a giveaway, bounded
        # like direct purchases by the free ceiling and the caller's budget.
        # Keyed like them on get_client_key, which groups an IPv6 caller's /64:
        # keyed on the full address, it could rotate addresses for fresh budgets (#468).
        from app.core.client_ip import get_client_key
        caller = get_client_key(request)
    hold, _refused, ceiling = spend_budget_tracker.reserve_spend(cost_bzz, caller)
    if hold is None:
        metrics.for_owner_batches_total.labels(status="ceiling").inc()
        if ceiling.get("state_unreadable"):
            # Today's spend record could not be read (#378): nothing is spent
            # until it is restored or the day rolls over.
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail={
                "code": "SPEND_BUDGET_UNAVAILABLE",
                "message": ("Batch purchases are paused until the operator restores the "
                            f"gateway's spend records, or until {ceiling['resets_at']}.")})
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail={
            "code": "GATEWAY_DAILY_SPEND_CEILING",
            "message": f"A daily spending limit is reached. It resets at {ceiling['resets_at']}.",
            "resets_at": ceiling["resets_at"]})

    # --- the signer, checked before the caller pays (#692) ---
    # createBatch refuses a busy signer with nothing sent. Checked here too,
    # so that the usual case is refused before settlement and costs the
    # caller nothing. Read-only; the RPC reads run off the event loop.
    try:
        await gnosis_chain_client.check_signer_available()
    except SignerBusy as e:
        spend_budget_tracker.release_hold(hold)
        metrics.for_owner_batches_total.labels(status="busy").inc()
        logger.warning(f"for-owner: refused before payment, {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            headers={"Retry-After": SIGNER_RETRY_AFTER_SECONDS}, detail={
            "code": "SIGNER_BUSY",
            "message": f"The gateway signer is busy ({e}). Nothing was sent and you were not charged; retry later."})
    except GnosisChainError as e:
        # SignerStateUnavailable, or any other chain-client failure: the
        # state is unknown, so nothing is sent and nothing is settled.
        spend_budget_tracker.release_hold(hold)
        metrics.for_owner_batches_total.labels(status="error").inc()
        logger.error(f"for-owner: could not check the signer before payment: {exc_text(e)}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            headers={"Retry-After": SIGNER_RETRY_AFTER_SECONDS}, detail={
            "code": "SIGNER_STATE_UNAVAILABLE",
            "message": ("The gateway could not read its signer's state. "
                        "Nothing was sent and you were not charged; retry later.")})
    except BaseException:
        # Interrupted (cancelled): nothing sent, nothing settled.
        spend_budget_tracker.release_hold(hold)
        raise

    # --- x402 settlement, immediately before the irreversible step ---
    try:
        await settle_payment(request)
    except BaseException:
        # Refused, outcome unknown, or interrupted: whatever happened to the
        # payment, createBatch never ran, so no BZZ was spent.
        spend_budget_tracker.release_hold(hold)
        raise
    # A no-op settle (free tier, x402 off) collected nothing.
    settled = getattr(request.state, "x402_settlement", None) is not None

    # --- on-chain createBatch(owner=...) ---
    pending = False
    try:
        result = await gnosis_chain_client.create_batch(owner, amount, depth, immutable=body.immutable)
    except TransactionPending as e:
        # Broadcast, but the receipt wait failed: a timeout or an RPC error
        # while polling (#368). This used to surface as an error, which told
        # the caller they were not charged, while the transaction could still
        # mine and spend our BZZ. The outcome is
        # unknown, so it is reported as unknown: 202 with the tx hash. The
        # payment stays settled, the same fail-closed rule as the spend
        # limits: money is only given back when the spend certainly did not
        # happen, and here it most likely did.
        pending = True
        result = {"batch_id": e.batch_id, "tx_hash": e.tx_hash, "owner": e.owner}
        metrics.for_owner_batches_total.labels(status="pending").inc()
        # The error that ended the receipt wait is the innermost cause. Only
        # its type is logged: an RPC error's text can carry the RPC URL, and
        # with it a key.
        root = e
        while root.__cause__ is not None:
            root = root.__cause__
        cause = type(root).__name__ if root is not e else "unknown"
        logger.warning(f"for-owner: createBatch {e.tx_hash} receipt wait failed ({cause}); "
                       "reported as pending")
    except SignerBusy as e:
        # The signer became busy after the check above (a race). Nothing was
        # sent, so no BZZ moved; but a settled payment stands (#692).
        spend_budget_tracker.release_hold(hold)
        if settled:
            raise _paid_not_delivered(request, f"signer busy ({e})")
        metrics.for_owner_batches_total.labels(status="busy").inc()
        logger.warning(f"for-owner: refused, {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            headers={"Retry-After": SIGNER_RETRY_AFTER_SECONDS}, detail={
            "code": "SIGNER_BUSY",
            "message": f"The gateway signer is busy ({e}). Nothing was sent and you were not charged; retry later."})
    except GnosisChainError as e:
        # Raised when createBatch was never sent (a connection that was never
        # made, a failed RPC read or signing before the send (#776), a
        # transaction that could not be prepared, an approve whose receipt
        # wait failed) or when it reverted: no BZZ moved, so the hold
        # is given back. The caller's payment is another matter: settled, it
        # stands (#692). A createBatch whose receipt wait failed is not a
        # GnosisChainError: it raises TransactionPending above and keeps the
        # hold, since it may still mine.
        spend_budget_tracker.release_hold(hold)
        # The exception text is RPC and contract internals (#104, #380); it is
        # logged for the operator, by type and status only (#708), and not
        # returned to the caller.
        logger.error(f"for-owner: createBatch failed: {exc_text(e)}")
        if settled:
            raise _paid_not_delivered(request, "createBatch failed")
        metrics.for_owner_batches_total.labels(status="error").inc()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail={
            "code": "CREATE_BATCH_FAILED",
            "message": "The batch could not be created on chain. Try again later."})
    except BaseException:
        # Errors not classified above, such as a failure of
        # send_raw_transaction itself (#775). Whether anything reached the
        # node is unknown here, so the hold stays and is counted as uncertain.
        metrics.gateway_spend_uncertain_bzz_total.labels(operation="for-owner").inc(cost_bzz)
        raise

    batch_id = result["batch_id"]
    bid = batch_id[2:] if batch_id.startswith("0x") else batch_id  # Bee uses 64-hex, no 0x

    # propagation tracking + informational ownership record (on-chain is source of truth).
    # Also for a pending batch: its ID is already fixed, and if it mines the
    # record must exist. If it never mines, the record stays: nothing removes
    # it today, and it grants access to no batch that exists.
    record_purchase(bid)
    stamp_ownership_manager.register_stamp(batch_id=bid, owner=owner, mode="paid", source="created_for_owner")
    prop = swarm_api.calculate_propagation_signals(bid, usable=None)

    # metrics + audit (payer is the x402 caller; owner is the batch owner)
    if not pending:
        metrics.for_owner_batches_total.labels(status="success").inc()
        metrics.for_owner_bzz_spent_total.inc(total_cost_plur)
    try:
        log_stamp_purchased(
            client_ip=get_client_ip(request), stamp_id=bid, amount=amount, depth=depth,
            duration_hours=body.duration_hours, cost_bzz=round(cost_bzz, 8),
            wallet_address=payer or result["owner"],
        )
    except Exception as e:  # auditing must never fail the request
        logger.debug(f"for-owner: audit log failed: {e}")

    response = StampForOwnerResponse(
        batchID=bid,
        owner=result["owner"],
        depth=depth,
        duration_hours=body.duration_hours,
        txHash=result["tx_hash"],
        secondsSincePurchase=prop["secondsSincePurchase"],
        estimatedReadyAt=prop["estimatedReadyAt"],
        propagationStatus=prop["propagationStatus"],
    )
    if pending:
        response.confirmed = False
        response.message = (
            "createBatch was broadcast but not confirmed in time. "
            "It is pending and may still mine. Check txHash on Gnosis before retrying, "
            "or you may pay for a second batch."
        )
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=response.model_dump())
    return response
