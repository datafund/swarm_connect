# app/services/swarm_api.py
import asyncio
import datetime
import time
import httpx2
import logging
import re
import sys
from typing import Iterable, List, Dict, Any, NamedTuple, Optional, Tuple
from urllib.parse import quote, urljoin

from app.core.config import settings
from app.services.http_client import exc_text, get_client
from app.services.stamp_ownership import POOL_OWNER, stamp_ownership_manager
from app.services.metrics import bee_api_errors_total

logger = logging.getLogger(__name__)

# Gnosis produces a block roughly every 5 seconds.
BLOCKS_PER_HOUR = 720

# Safety margin applied when converting a duration to a postage amount. See
# calculate_stamp_amount() for why an exact calculation is reliably rejected.
AMOUNT_MARGIN_FRACTION = 0.05



def coerce_int(value, default: int = 0) -> int:
    """Coerce a Bee API field to int, falling back to `default`.

    Bee returns numeric fields as ints, as decimal strings, and as null or ""
    depending on the endpoint and on how far through startup the node is.
    `int(d.get(k, default))` is not enough: the default only applies when the
    key is ABSENT, so a present-but-null or empty value raises instead. That
    exception propagates out of whatever is reading the response and can fail
    an entire operation over one malformed field.
    """
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class BeeResponseError(ValueError):
    """Bee answered 2xx with a body of an unexpected shape.

    A failed read of Bee, not a fault in the caller's request. It is a
    ValueError so that existing `except ValueError` handlers still catch it.
    """


def _record_bee_error(endpoint: str):
    """Increment Bee API error counter for the given endpoint.

    Called from `except` blocks. A call the gateway's own Bee call gate refused
    (#588) never reached Bee, so it is not counted as a Bee error; the gate
    counts it in gateway_bee_call_rejections_total.
    """
    from app.services.bee_gate import BeeBusyError
    if isinstance(sys.exc_info()[1], BeeBusyError):
        return
    try:
        bee_api_errors_total.labels(endpoint=endpoint).inc()
    except Exception:
        pass  # Never let metrics break the request

async def get_all_stamps() -> List[Dict[str, Any]]:
    """
    Fetches all postage stamp batches from the configured Swarm Bee node.

    Returns:
        A list of dictionaries, each representing a stamp batch.

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails.
        BeeResponseError: If the body is not JSON, or not a list or {"batches": [...]}.
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "batches")
    try:
        client = get_client()
        response = await client.get(api_url, timeout=10)
        response.raise_for_status()

        try:
            data = response.json()
        except ValueError as e:
            raise BeeResponseError("Swarm API /batches response is not JSON") from e
        # A body of any other shape is a failed read, not an empty node: read
        # as [], it told the pool every batch it holds had gone.
        if isinstance(data, dict) and isinstance(data.get("batches"), list):
            return data["batches"]
        if isinstance(data, list):
            return data
        raise BeeResponseError(f"Unexpected /batches response shape from Swarm API: {type(data).__name__}")

    except BeeResponseError as e:
        _record_bee_error("batches")
        logger.error(f"Error fetching stamps from Swarm API ({api_url}): {exc_text(e)}")
        raise

    except httpx2.HTTPError as e:
        _record_bee_error("batches")
        logger.error(f"Error fetching stamps from Swarm API ({api_url}): {exc_text(e)}")
        raise

    except Exception as e:
        # Catch other potential errors like JSON decoding
        logger.error(f"An unexpected error occurred while processing Swarm API response: {exc_text(e)}")
        raise



async def get_local_stamps() -> List[Dict[str, Any]]:
    """
    Fetches local postage stamp data from the configured Swarm Bee node.
    This endpoint provides richer information including utilization, usable status,
    owner information, and actual amounts.

    Returns:
        A list of dictionaries representing local stamp data with detailed information.
        Returns an empty list if the request fails or no stamps are found.

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails.
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "stamps")
    try:
        client = get_client()
        response = await client.get(api_url, timeout=10)
        response.raise_for_status()

        data = response.json()
        if isinstance(data, dict) and "stamps" in data:
            stamps = data.get("stamps")
            if isinstance(stamps, list):
                return stamps
            else:
                logger.warning(f"Local stamps API response 'stamps' field is not a list: {type(stamps)}")
                return []
        elif isinstance(data, list):
            # Handle case where API directly returns a list
            return data
        else:
            logger.warning(f"Unexpected data structure from local stamps API: {type(data)}")
            return []

    except httpx2.HTTPError as e:
        logger.warning(f"Error fetching local stamps from Swarm API ({api_url}): {exc_text(e)}")
        # Don't re-raise here - we want to continue even if local stamps fail
        return []
    except Exception as e:
        logger.warning(f"An unexpected error occurred while processing local stamps response: {exc_text(e)}")
        return []


async def purchase_postage_stamp(amount: int, depth: int, label: Optional[str] = None,
                                 timeout: Optional[float] = None) -> str:
    """
    Purchases a new postage stamp from the configured Swarm Bee node.

    Args:
        amount: The amount of the postage stamp in wei
        depth: The depth of the postage stamp
        label: Optional user-defined label for the stamp
        timeout: Seconds to wait for Bee (default SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS)

    Returns:
        The batchID of the purchased stamp

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed or missing expected fields
    """
    # Ensure amount is an integer to prevent string multiplication in URL
    amount = int(amount)
    if amount <= 0:
        raise ValueError(f"Stamp amount must be positive, got {amount}")

    api_url = urljoin(str(settings.SWARM_BEE_API_URL), f"stamps/{amount}/{depth}")

    # Bee reads the label from the query string. It used to be sent in a JSON
    # body, which Bee ignores, so every label was silently dropped (#400 needs
    # it to find a purchase whose response was lost).
    params = {"label": label} if label else None

    try:
        client = get_client()
        response = await client.post(api_url, params=params,
                                     timeout=timeout or settings.SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS)

        response.raise_for_status()
        response_json = response.json()

        batch_id = response_json.get("batchID")
        if not batch_id:
            raise ValueError("API Response missing 'batchID' from purchase")

        logger.info(f"Successfully purchased stamp with batch ID: {batch_id}")
        return batch_id

    except httpx2.HTTPError as e:
        _record_bee_error("purchase")
        logger.error(f"Error purchasing stamp from Swarm API ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing stamp purchase response: {exc_text(e)}")
        raise ValueError(f"Could not parse stamp purchase response: {e}") from e


_TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
# PostageStamp.createBatch(address _owner, uint256 _initialBalancePerChunk,
# uint8 _depth, uint8 _bucketDepth, bytes32 _nonce, bool _immutable).
_CREATE_BATCH_TYPES = ["address", "uint256", "uint8", "uint8", "bytes32", "bool"]
_CREATE_BATCH_SIGNATURE = b"createBatch(address,uint256,uint8,uint8,bytes32,bool)"


class ReceiptTimeout(NamedTuple):
    """Bee's createBatch transaction for a purchase whose receipt wait timed out (#815)."""
    tx_hash: str
    batch_id: str


async def batch_id_from_receipt_timeout(e: BaseException, depth: int, amount: int,
                                        attempts: int = 3, interval: float = 2.0) -> Optional[ReceiptTimeout]:
    """The batch ID a purchase that Bee answered 504 will have, or None (#815).

    From v2.8.4, Bee waits at most 120 s for the createBatch receipt and then
    answers 504 with the transaction hash in `txHash`. A batch mined later is
    stored with the label "recovered", so the purchase label never appears.

    The batch ID is keccak256(abi.encode(sender, nonce)) (PostageStamp
    createBatch). Bee sends createBatch from its own wallet with `_owner` set to
    that same wallet and a random 32-byte `_nonce`, and keeps the transaction it
    sent: GET /transactions/{txHash} returns its calldata. The ID derived from
    that calldata belongs to this purchase and to no other, because the nonce is
    random and only this purchase's transaction carries it. Resending the
    transaction with new fees keeps the calldata, so the ID holds whichever
    hash is mined.

    Only trusted when the calldata is a createBatch with this purchase's depth
    and amount: a 504 can also carry the hash of an expireLimited transaction
    Bee sends first. Any other case (another status, no or malformed body or
    txHash, the transaction lookup failing) returns None, and the caller falls
    back to the label lookup.
    """
    if not isinstance(e, httpx2.HTTPStatusError) or e.response is None or e.response.status_code != 504:
        return None
    try:
        body = e.response.json()
    except Exception:
        return None
    tx_hash = body.get("txHash") if isinstance(body, dict) else None
    if not isinstance(tx_hash, str) or not _TX_HASH_RE.match(tx_hash):
        return None

    api_url = urljoin(str(settings.SWARM_BEE_API_URL), f"transactions/{tx_hash}")
    data = None
    for attempt in range(max(1, attempts)):
        try:
            response = await get_client().get(api_url, timeout=10)
            if response.status_code == 404:
                logger.warning(f"Bee does not know transaction {tx_hash} from its 504; using the label lookup")
                return None
            response.raise_for_status()
            info = response.json()
            data = info.get("data") if isinstance(info, dict) else None
            break
        except Exception as lookup_error:
            logger.warning(f"Reading Bee transaction {tx_hash} failed: {exc_text(lookup_error)}")
            if attempt + 1 < max(1, attempts):
                await asyncio.sleep(interval)
    if not isinstance(data, str):
        return None

    try:
        from eth_abi import decode as abi_decode
        from eth_utils import keccak
        from app.services.gnosis_chain import compute_batch_id
        raw = bytes.fromhex(data[2:] if data.startswith(("0x", "0X")) else data)
        if raw[:4] != keccak(_CREATE_BATCH_SIGNATURE)[:4]:
            logger.warning(f"Bee transaction {tx_hash} from a 504 is not a createBatch; using the label lookup")
            return None
        owner, initial_balance, tx_depth, _bucket_depth, nonce, _immutable = abi_decode(
            _CREATE_BATCH_TYPES, raw[4:])
    except Exception as decode_error:
        logger.warning(f"Could not decode Bee transaction {tx_hash}: {exc_text(decode_error)}")
        return None
    if int(initial_balance) != int(amount) or int(tx_depth) != int(depth):
        logger.warning(f"Bee transaction {tx_hash} from a 504 is a createBatch for another amount or depth; "
                       "using the label lookup")
        return None
    batch_id = compute_batch_id(owner, nonce)[2:].lower()
    return ReceiptTimeout(tx_hash=tx_hash, batch_id=batch_id)


async def find_purchased_batch(label: str, depth: int, amount: int, is_known, min_block: Optional[int],
                               wait_seconds: float, interval: float = 3.0,
                               batch_id: Optional[str] = None) -> Optional[str]:
    """Find a batch whose purchase response was lost (#400).

    When Bee's POST /stamps gives no answer, the purchase may still go through.
    Look for it in the node's own batches by what it was bought with. `label`
    must be unique to this purchase (the gateway adds a random suffix), and a
    match must also have the depth and amount, not be registered to anyone
    (is_known), and, when min_block is known, be created at or after it (the
    node's block when the purchase started), so an older batch can never match.

    Bee labels a batch it learns about only from the chain "recovered". Those
    are NOT matched by depth and amount: nothing ties one to this purchase
    rather than to another purchase in flight at the same time. The one
    exception is `batch_id`: the exact ID derived from this purchase's own
    createBatch transaction (batch_id_from_receipt_timeout, #815). A batch
    with that ID matches whatever its label, with the same other conditions.

    Polls for up to wait_seconds, because a new batch appears only once Bee has
    seen it on-chain. A failed poll counts as "not found yet". Returns None
    unless exactly one batch matches.
    """
    expected = batch_id.lower() if batch_id else None

    def matches(s: Dict[str, Any]) -> bool:
        if not s.get("batchID"):
            return False
        by_label = s.get("label") == label
        by_id = expected is not None and str(s["batchID"]).lower() == expected
        return ((by_label or by_id)
                and coerce_int(s.get("depth"), -1) == depth and str(s.get("amount")) == str(amount)
                and (min_block is None or coerce_int(s.get("blockNumber"), -1) >= min_block)
                and not is_known(s["batchID"]))

    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            found = [s["batchID"] for s in await get_local_stamps() if matches(s)]
        except Exception as e:
            logger.warning(f"Lost purchase lookup: listing failed ({exc_text(e)}); retrying")
            found = []
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            logger.warning(f"Lost purchase lookup: {len(found)} batches match label {label!r}; not guessing")
            return None
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(interval)


async def extend_postage_stamp(stamp_id: str, amount: int) -> str:
    """
    Extends an existing postage stamp by adding more funds to it.

    Args:
        stamp_id: The batch ID of the stamp to extend
        amount: Additional amount to add to the stamp in wei

    Returns:
        The batchID of the extended stamp (should be same as input stamp_id)

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed or missing expected fields
    """
    # Ensure amount is an integer to prevent string multiplication in URL
    amount = int(amount)
    if amount <= 0:
        raise ValueError(f"Extension amount must be positive, got {amount}")

    api_url = urljoin(str(settings.SWARM_BEE_API_URL), f"stamps/topup/{stamp_id}/{amount}")
    headers = {"Content-Type": "application/json"}

    try:
        client = get_client()
        response = await client.patch(api_url, headers=headers, timeout=120)
        response.raise_for_status()

        # The topup endpoint typically returns the updated batch information
        # We'll extract the batchID to confirm the operation
        response_json = response.json()
        batch_id = response_json.get("batchID", stamp_id)  # Fallback to original stamp_id

        logger.info(f"Successfully extended stamp {stamp_id} with amount {amount}")
        return batch_id

    except httpx2.HTTPError as e:
        logger.error(f"Error extending stamp {stamp_id} from Swarm API ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing stamp extension response for {stamp_id}: {exc_text(e)}")
        raise ValueError(f"Could not parse stamp extension response: {e}") from e


# Why a stamp cannot be used. A bare boolean forced every consumer to invent a
# label for it, and they chose "Expired" — which is wrong for five of the six
# causes, and actively misleading when a longer-lived stamp is shown as expired
# next to shorter-lived usable ones (issue #252).
UNUSABLE_NOT_FOUND = "not_found"
UNUSABLE_EXPIRED = "expired"
UNUSABLE_EXPIRING_SOON = "expiring_soon"
UNUSABLE_FULL = "full"
UNUSABLE_INVALID_DEPTH = "invalid_depth"
UNUSABLE_UNREADABLE = "unreadable"

_UNUSABLE_MESSAGES = {
    UNUSABLE_NOT_FOUND: "the batch does not exist on this node",
    UNUSABLE_EXPIRED: "the batch has expired",
    UNUSABLE_EXPIRING_SOON: "the batch expires too soon to rely on",
    UNUSABLE_FULL: "the batch is full — no capacity remains, regardless of TTL",
    UNUSABLE_INVALID_DEPTH: "the batch depth is outside the usable range (16-32)",
    UNUSABLE_UNREADABLE: "the batch data could not be read",
}


def get_unusable_reason(stamp: Dict[str, Any],
                        utilization_percent: Optional[float] = None) -> Optional[Dict[str, str]]:
    """Return why a stamp cannot be used, or None when it can.

    The caller's correct response differs per cause — wait, re-purchase, or pick
    a different stamp — so the cause has to survive as far as the caller rather
    than being flattened into one boolean.

    Returns a dict with `code` and `message`, or None if the stamp is usable.
    """
    def reason(code):
        return {"code": code, "message": _UNUSABLE_MESSAGES[code]}

    try:
        if not stamp.get("exists", True):
            return reason(UNUSABLE_NOT_FOUND)

        # Deliberately NOT coerce_int() here. That helper returns its default on
        # unreadable input, which would turn a TTL we cannot parse into 0 and
        # report the batch as "expired" — collapsing the very distinction this
        # function exists to make. Raising lets it be reported as "unreadable",
        # which is the honest answer and tells the caller something different.
        batch_ttl = int(stamp.get("batchTTL", 0) or 0)
        if batch_ttl <= 0:
            return reason(UNUSABLE_EXPIRED)

        # Immutable batches cannot be topped up, so they need more headroom
        # before the remaining TTL stops being dependable.
        is_immutable = stamp.get("immutableFlag", False) or stamp.get("immutable", False)
        min_ttl = 3600 if is_immutable else 60
        if batch_ttl < min_ttl:
            # Distinct from expired: it still has time left, just not enough.
            return reason(UNUSABLE_EXPIRING_SOON)

        depth = int(stamp.get("depth", 0) or 0)
        if depth < 16 or depth > 32:
            return reason(UNUSABLE_INVALID_DEPTH)

        # A full batch is unusable no matter how long it lives. This is the case
        # that produced the contradiction in #252: a longer-lived batch reported
        # as "Expired" beside shorter-lived usable ones.
        if utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_FULL:
            return reason(UNUSABLE_FULL)

        return None

    except (ValueError, TypeError) as e:
        logger.warning(f"Error calculating usable status for stamp: {exc_text(e)}")
        return reason(UNUSABLE_UNREADABLE)


def bee_reports_not_usable(stamp: Dict[str, Any]) -> bool:
    """True when Bee itself lists the batch as not usable: it is still activating.

    Bee sets `usable: false` only while fewer than 10 blocks have passed since
    the batch's creation block (IssuerUsable, pkg/postage/service.go in Bee
    v2.8.5). A full batch stays `usable: true` at Bee. get_all_stamps_processed
    overrides `usable` to False for a full batch (and the other derived causes
    above) and records why in `unusableReason`, so a False with no reason is
    Bee's own verdict. The stamp pool holds a batch on the same test (#819).
    """
    return stamp.get("usable") is False and not stamp.get("unusableReason")


def calculate_usable_status(stamp: Dict[str, Any], utilization_percent: Optional[float] = None) -> bool:
    """
    Calculates if a stamp is usable based on available data.

    Thin wrapper over get_unusable_reason(), kept for callers that only need the
    boolean. Prefer get_unusable_reason() where the reason matters.
    """
    return get_unusable_reason(stamp, utilization_percent) is None


def merge_stamp_data(global_stamp: Dict[str, Any], local_stamp: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Merges global stamp data with local stamp data, preferring local data when available.

    Args:
        global_stamp: Stamp data from /batches endpoint (global view)
        local_stamp: Stamp data from /stamps endpoint (local node view) or None

    Returns:
        Merged stamp data with priority given to local information
    """
    merged = global_stamp.copy()

    if local_stamp:
        # Prefer local data for these fields as they're more accurate
        if local_stamp.get("utilization") is not None:
            merged["utilization"] = local_stamp["utilization"]
        if local_stamp.get("usable") is not None:
            merged["usable"] = local_stamp["usable"]
        if local_stamp.get("label") is not None:
            merged["label"] = local_stamp["label"]
        if local_stamp.get("amount"):
            merged["amount"] = str(local_stamp["amount"])
        if local_stamp.get("owner"):
            merged["owner"] = local_stamp["owner"]
        # Local stamps might have more current blockNumber, exists, etc.
        if local_stamp.get("blockNumber") is not None:
            merged["blockNumber"] = local_stamp["blockNumber"]
        if local_stamp.get("exists") is not None:
            merged["exists"] = local_stamp["exists"]
        if local_stamp.get("immutableFlag") is not None:
            merged["immutableFlag"] = local_stamp["immutableFlag"]
        if local_stamp.get("batchTTL") is not None:
            merged["batchTTL"] = local_stamp["batchTTL"]

    # Handle global API's "immutable" field if local doesn't have "immutableFlag"
    if merged.get("immutableFlag") is None and global_stamp.get("immutable") is not None:
        merged["immutableFlag"] = global_stamp["immutable"]

    return merged


def calculate_utilization_percent(
    utilization: Optional[int],
    depth: Optional[int],
    bucket_depth: Optional[int]
) -> Optional[float]:
    """
    Calculates the utilization percentage of a stamp.

    The utilization field from Bee represents the maximum bucket fill level.
    Total buckets = 2^(depth - bucketDepth)
    Percentage = (utilization / totalBuckets) * 100

    Args:
        utilization: Raw utilization value (max bucket fill level)
        depth: Stamp depth
        bucket_depth: Bucket depth

    Returns:
        Utilization as a percentage (0-100), rounded to 2 decimal places.
        Returns None if any required value is missing.
    """
    if utilization is None or depth is None or bucket_depth is None:
        return None

    try:
        # Calculate total buckets: 2^(depth - bucketDepth)
        total_buckets = 2 ** (depth - bucket_depth)

        if total_buckets <= 0:
            return None

        # Calculate percentage
        percent = (utilization / total_buckets) * 100

        # Cap at 100% (defensive, shouldn't happen normally)
        percent = min(percent, 100.0)

        # Round to 2 decimal places
        return round(percent, 2)

    except (ValueError, TypeError, OverflowError) as e:
        logger.warning(f"Error calculating utilization percent: {exc_text(e)}")
        return None


# Utilization threshold constants
UTILIZATION_THRESHOLD_WARNING = 80.0   # 80% - approaching full
UTILIZATION_THRESHOLD_CRITICAL = 95.0  # 95% - nearly full
UTILIZATION_THRESHOLD_FULL = 100.0     # 100% - completely full


def calculate_utilization_status(
    utilization_percent: Optional[float]
) -> tuple[Optional[str], Optional[str]]:
    """
    Calculates the utilization status and warning message based on percentage.

    Thresholds:
    - 0-80%: "ok" - Stamp has plenty of capacity
    - 80-95%: "warning" - Stamp is approaching full capacity
    - 95-99.99%: "critical" - Stamp is nearly full
    - 100%: "full" - Stamp is completely full, cannot accept more data

    Args:
        utilization_percent: Utilization as a percentage (0-100)

    Returns:
        Tuple of (status, warning_message):
        - status: One of "ok", "warning", "critical", "full", or None if unknown
        - warning_message: Human-readable warning message, or None if ok/unknown
    """
    if utilization_percent is None:
        return (None, None)

    if utilization_percent >= UTILIZATION_THRESHOLD_FULL:
        return (
            "full",
            "Stamp is completely full (100% utilized). No more data can be uploaded with this stamp. "
            "Please purchase a new stamp or extend an existing one with more capacity."
        )
    elif utilization_percent >= UTILIZATION_THRESHOLD_CRITICAL:
        return (
            "critical",
            f"Stamp is nearly full ({utilization_percent}% utilized). "
            "Consider purchasing a new stamp soon to avoid upload failures."
        )
    elif utilization_percent >= UTILIZATION_THRESHOLD_WARNING:
        return (
            "warning",
            f"Stamp is approaching full capacity ({utilization_percent}% utilized). "
            "Monitor usage and consider purchasing additional stamps."
        )
    else:
        return ("ok", None)


def calculate_propagation_signals(batch_id: str, usable: Optional[bool]) -> Dict[str, Any]:
    """
    Calculates propagation timing signals for a stamp.

    Logic:
    - If usable is True → "ready" (regardless of tracker state)
    - If tracked and within propagation window → "propagating" with timing fields
    - If tracked and past window → "ready"
    - If not tracked and usable is False → "unknown" (external stamp)
    - If not tracked and usable is None → "unknown"

    Returns:
        Dict with keys: secondsSincePurchase, estimatedReadyAt, propagationStatus
        (all may be None)
    """
    from app.services.stamp_tracker import get_purchase_time

    result = {
        "secondsSincePurchase": None,
        "estimatedReadyAt": None,
        "propagationStatus": None,
    }

    purchase_time = get_purchase_time(batch_id)
    propagation_seconds = settings.STAMP_PROPAGATION_SECONDS

    if usable is True:
        # Stamp is usable — always "ready"
        result["propagationStatus"] = "ready"
        if purchase_time:
            now = datetime.datetime.now(datetime.timezone.utc)
            result["secondsSincePurchase"] = int((now - purchase_time).total_seconds())
            estimated_ready = purchase_time + datetime.timedelta(seconds=propagation_seconds)
            result["estimatedReadyAt"] = estimated_ready.isoformat()
        return result

    if purchase_time:
        now = datetime.datetime.now(datetime.timezone.utc)
        elapsed = int((now - purchase_time).total_seconds())
        estimated_ready = purchase_time + datetime.timedelta(seconds=propagation_seconds)

        result["secondsSincePurchase"] = elapsed
        result["estimatedReadyAt"] = estimated_ready.isoformat()

        if elapsed >= propagation_seconds:
            result["propagationStatus"] = "ready"
        else:
            result["propagationStatus"] = "propagating"
        return result

    # Not tracked by this gateway
    result["propagationStatus"] = "unknown"
    return result


async def get_all_stamps_processed() -> List[Dict[str, Any]]:
    """
    Fetches all postage stamp batches and processes them with expiration calculations.
    Merges global batch data with local stamp information for comprehensive results.

    Returns:
        A list of processed stamp dictionaries with merged global/local data,
        calculated expiration times, and accurate usable status.

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails.
        BeeResponseError: If the /batches body is not JSON, or not a list or {"batches": [...]}.
    """
    # Get stamps data from both endpoints in parallel
    global_stamps, local_stamps = await asyncio.gather(
        get_all_stamps(),   # /batches endpoint
        get_local_stamps()  # /stamps endpoint
    )

    # Create a lookup dictionary for local stamps by batchID
    local_stamps_dict = {stamp.get("batchID"): stamp for stamp in local_stamps if stamp.get("batchID")}

    processed_stamps = []

    for global_stamp in global_stamps:
        try:
            batch_id = global_stamp.get("batchID")
            if not batch_id:
                logger.warning("Skipping stamp with missing batchID")
                continue

            # Find corresponding local stamp data
            local_stamp = local_stamps_dict.get(batch_id)

            # Merge global and local data
            merged_stamp = merge_stamp_data(global_stamp, local_stamp)

            # Calculate expiration time
            batch_ttl = coerce_int(merged_stamp.get("batchTTL"), 0)
            if batch_ttl < 0:
                logger.warning(f"Stamp {batch_id} has negative TTL: {batch_ttl}. Treating as 0.")
                batch_ttl = 0

            # Calculate expiration based on current time + TTL
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            expiration_time_utc = now_utc + datetime.timedelta(seconds=batch_ttl)
            expiration_str = expiration_time_utc.strftime('%Y-%m-%d-%H-%M')

            # Calculate utilization percentage first (needed for usable status)
            utilization_percent = calculate_utilization_percent(
                merged_stamp.get("utilization"),
                merged_stamp.get("depth"),
                merged_stamp.get("bucketDepth")
            )

            # Calculate utilization status and warning
            utilization_status, utilization_warning = calculate_utilization_status(utilization_percent)

            # Use local usable status if available, otherwise calculate
            # Note: We always recalculate if utilization is 100% to ensure usable=false
            usable = merged_stamp.get("usable")
            if usable is None or (utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_FULL):
                unusable = get_unusable_reason(merged_stamp, utilization_percent)
                usable = unusable is None
            elif not usable:
                # The node reported it unusable without us deriving that. Still
                # explain why where we can, so a caller is never told a stamp is
                # unusable with no indication of what to do about it.
                unusable = get_unusable_reason(merged_stamp, utilization_percent)
            else:
                unusable = None

            # Calculate propagation signals
            propagation = calculate_propagation_signals(batch_id, usable)

            # Determine access mode from ownership registry
            ownership_info = stamp_ownership_manager.get_stamp_info(batch_id)
            if ownership_info:
                owner = ownership_info.get("owner")
                if owner == POOL_OWNER:
                    # Gateway inventory. Reported distinctly because the
                    # alternatives both lie: "shared" tells a client it may use
                    # the batch, which check_access refuses, and null means
                    # "unknown to the registry", which it is not. A caller gets
                    # one of these by acquiring it, which re-registers it to them.
                    access_mode = "pool"
                elif ownership_info.get("mode") == "paid":
                    access_mode = "owned"
                else:
                    access_mode = "shared"
            else:
                access_mode = None

            # Create processed stamp data
            processed_stamp = {
                "batchID": batch_id,
                "utilization": merged_stamp.get("utilization"),
                "utilizationPercent": utilization_percent,
                "utilizationStatus": utilization_status,
                "utilizationWarning": utilization_warning,
                "usable": usable,
                # Carried through explicitly: this dict is assembled field by
                # field, so anything not listed here never reaches the caller.
                "unusableReason": unusable["code"] if unusable else None,
                "unusableMessage": unusable["message"] if unusable else None,
                "label": merged_stamp.get("label"),
                "secondsSincePurchase": propagation["secondsSincePurchase"],
                "estimatedReadyAt": propagation["estimatedReadyAt"],
                "propagationStatus": propagation["propagationStatus"],
                "depth": merged_stamp.get("depth"),
                "amount": str(merged_stamp.get("amount", "")),  # Ensure amount is string
                "bucketDepth": merged_stamp.get("bucketDepth"),
                "blockNumber": merged_stamp.get("blockNumber"),
                "immutableFlag": merged_stamp.get("immutableFlag"),
                "batchTTL": batch_ttl,
                "exists": merged_stamp.get("exists", True),
                "owner": merged_stamp.get("owner"),  # New field from local data
                "accessMode": access_mode,
                "expectedExpiration": expiration_str,
                "local": local_stamp is not None  # True if stamp found in local data
            }
            processed_stamps.append(processed_stamp)

        except (ValueError, TypeError, KeyError) as e:
            logger.warning(f"Skipping malformed stamp data: {exc_text(e)}")
            continue

    return processed_stamps


# Default redundancy level for erasure coding (2 = Strong)
DEFAULT_REDUNDANCY_LEVEL = 2

# Valid redundancy levels and their names
# See: https://docs.ethswarm.org/docs/concepts/DISC/erasure-coding/
REDUNDANCY_LEVELS = {
    0: "none",      # No erasure coding, 0% chunk loss tolerance
    1: "medium",    # 1% chunk loss tolerance
    2: "strong",    # 5% chunk loss tolerance (default)
    3: "insane",    # 10% chunk loss tolerance
    4: "paranoid",  # 50% chunk loss tolerance
}

# Erasure-coding group per redundancy level (#429): (data chunks, parity chunks)
# in a full group. Bee splits a file's chunks into groups of
# Level.GetMaxShards() data chunks (128 branches minus the parities) and adds
# getParities(GetMaxShards()) parity chunks to each group, at every level of the
# chunk tree. Values from ethersphere/bee v2.8.1, pkg/file/redundancy/level.go
# (mediumEt, strongEt, insaneEt, paranoidEt; unchanged since v2.7.0). Level 0
# adds no parity. Unencrypted uploads only: the gateway does not expose
# encryption, and encrypted chunks use other tables (encMediumEt and so on).
#
# A full group is the smallest overhead Bee adds. A small file, or the last
# partial group of a larger one, gets proportionally more parity (one data
# chunk at STRONG gets 4), and the root chunk is also stored as 2/4/8/16
# dispersed replicas. Those extra bytes are not priced.
REDUNDANCY_ERASURE_GROUP = {
    1: (119, 9),    # MEDIUM
    2: (107, 21),   # STRONG
    3: (97, 31),    # INSANE
    4: (39, 89),    # PARANOID
}


def redundancy_overhead_factor(level: int) -> float:
    """Bytes Bee pushes per data byte at this redundancy level (1.0 for none)."""
    if level not in REDUNDANCY_ERASURE_GROUP:
        return 1.0
    data, parities = REDUNDANCY_ERASURE_GROUP[level]
    return (data + parities) / data


def bytes_with_redundancy(size_bytes: int, level: int) -> int:
    """`size_bytes` of data plus its full-group parity at `level`, rounded up."""
    if level not in REDUNDANCY_ERASURE_GROUP:
        return size_bytes
    data, parities = REDUNDANCY_ERASURE_GROUP[level]
    return -(-size_bytes * (data + parities) // data)


def validate_redundancy_level(level: int) -> None:
    """
    Validate that a redundancy level is within the valid range (0-4).

    Args:
        level: The redundancy level to validate

    Raises:
        ValueError: If level is not in the valid range
    """
    if level not in REDUNDANCY_LEVELS:
        valid_levels = ", ".join(f"{k}={v}" for k, v in REDUNDANCY_LEVELS.items())
        raise ValueError(
            f"Invalid redundancy level {level}. Must be 0-4 ({valid_levels})"
        )


# How long the gateway waits for Bee to answer an upload. On a direct upload
# (deferred=false) Bee answers only after the network has taken the data.
UPLOAD_TIMEOUT_SECONDS = 60
COLLECTION_UPLOAD_TIMEOUT_SECONDS = 120
CHUNK_UPLOAD_TIMEOUT_SECONDS = 60

# Bee 2.8.4+ answers a direct upload with 500 {"message": "could not sync
# chunk"} when no node at the chunk's full storage radius gave a receipt
# (#816; Bee v2.8.5 pkg/api/api.go:143, sent from bzz.go, dirs.go, chunk.go
# and bytes.go). Bee 2.8.1 has no such answer.
BEE_COULD_NOT_SYNC_TEXT = "could not sync chunk"

_DEFERRED_HINT = (
    " Or upload with deferred=true: Bee then stores the data on its own node first "
    "and sends it to the network in the background, without confirming that it arrives."
)


def is_bee_could_not_sync(exc: BaseException) -> bool:
    """True when Bee refused an upload with 500 "could not sync chunk" (#816).

    Reads the "message" field of Bee's JSON error body. Any other status, body
    or message, or a body that is not JSON, is False.
    """
    if not isinstance(exc, httpx2.HTTPStatusError):
        return False
    response = getattr(exc, "response", None)
    if response is None or response.status_code != 500:
        return False
    try:
        body = response.json()
    except Exception:
        return False
    message = body.get("message") if isinstance(body, dict) else None
    return isinstance(message, str) and BEE_COULD_NOT_SYNC_TEXT in message.strip().lower()


def is_upload_read_timeout(exc: BaseException) -> bool:
    """True when Bee took the upload but did not answer in time.

    Only httpx2.ReadTimeout: a connect, write or pool timeout, or a refused
    Bee call slot, says nothing about Bee storing the data.
    """
    return isinstance(exc, httpx2.ReadTimeout)


def upload_sync_failed_detail(deferred: bool) -> Dict[str, str]:
    """The error detail for a Bee "could not sync chunk" refusal (#816)."""
    message = (
        "The Bee node could not store the data at enough of the network nodes "
        "responsible for it, and returned no reference (Bee: \"could not sync chunk\"). "
        "Retry later."
    )
    if not deferred:
        message += _DEFERRED_HINT
    return {"code": "UPLOAD_SYNC_FAILED", "message": message}


def upload_timeout_detail(timeout_seconds: int, deferred: bool) -> Dict[str, str]:
    """The error detail for an upload Bee did not answer in time (#816)."""
    message = (
        f"The Bee node did not confirm the upload within {timeout_seconds} seconds. "
        "The data may be partly stored, or not stored. Retry later."
    )
    if not deferred:
        message += _DEFERRED_HINT
    return {"code": "UPLOAD_TIMEOUT", "message": message}


async def upload_data_to_swarm(
    data: bytes,
    stamp_id: str,
    content_type: str = "application/json",
    deferred: bool = False,
    redundancy_level: Optional[int] = None
) -> str:
    """
    Uploads data to the Swarm network using the configured Bee node.

    Erasure coding is enabled by default with redundancy level 2 (Strong) for reliability.

    Args:
        data: The data to upload as bytes
        stamp_id: The postage stamp batch ID to use for the upload
        content_type: MIME type of the content
        deferred: If True, use deferred upload mode (data goes to local node first,
                  then syncs to network asynchronously). If False (default), use direct
                  upload mode (chunks uploaded directly to network, ensuring immediate availability).
        redundancy_level: Erasure coding level (0-4). If None, uses DEFAULT_REDUNDANCY_LEVEL (2).
                         0=none, 1=medium, 2=strong, 3=insane, 4=paranoid

    Returns:
        The Swarm reference hash of the uploaded data

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed, missing expected fields, or redundancy level invalid
    """
    # Determine and validate redundancy level
    effective_redundancy = redundancy_level if redundancy_level is not None else DEFAULT_REDUNDANCY_LEVEL
    validate_redundancy_level(effective_redundancy)

    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "bzz")
    headers = {
        "Swarm-Postage-Batch-Id": stamp_id.lower(),
        "Content-Type": content_type,
        "Swarm-Redundancy-Level": str(effective_redundancy),
        "Swarm-Deferred-Upload": str(deferred).lower()
    }

    try:
        client = get_client()
        response = await client.post(api_url, content=data, headers=headers, timeout=UPLOAD_TIMEOUT_SECONDS)
        response.raise_for_status()

        response_json = response.json()
        reference = response_json.get("reference")
        if not reference:
            raise ValueError("API Response missing 'reference' from upload")

        logger.info(f"Successfully uploaded data to Swarm with reference: {reference}")
        return reference

    except httpx2.HTTPError as e:
        _record_bee_error("upload")
        logger.error(f"Error uploading data to Swarm API ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing data upload response: {exc_text(e)}")
        raise ValueError(f"Could not parse data upload response: {e}") from e


# Tag deletes started after a cancelled deferred chunk upload; kept so the
# tasks are not garbage-collected before they finish (#818).
_chunk_tag_delete_tasks: "set[asyncio.Task]" = set()


async def _create_chunk_tag() -> int:
    """Create a Bee tag (POST /tags) for one deferred chunk upload (#818).

    Bee defers a pre-stamped chunk on POST /chunks only when the Swarm-Tag
    header names an existing tag (pkg/api/chunk.go, v2.8.1 to v2.8.5).
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "tags")
    try:
        response = await get_client().post(api_url, timeout=10)
        response.raise_for_status()
        uid = coerce_int(response.json().get("uid"))
    except httpx2.HTTPError as e:
        _record_bee_error("chunk_upload")
        logger.error(f"Error creating a tag for a deferred chunk upload ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, AttributeError) as e:
        raise BeeResponseError(f"Could not parse tag creation response: {e}") from e
    if uid <= 0:
        raise BeeResponseError("Bee's tag creation response has no uid")
    return uid


async def _delete_chunk_tag(uid: int) -> None:
    """Delete a deferred chunk's tag (DELETE /tags/{uid}); best effort (#818).

    Bee keeps tags until they are deleted. Deleting it right after the upload
    does not stop the chunk from syncing: the pusher and its receipt handling
    do not need the tag. A failure leaves one small tag item in Bee.
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), f"tags/{uid}")
    try:
        response = await get_client().delete(api_url, timeout=10)
        response.raise_for_status()
    except Exception as e:
        # Not counted as a Bee error: the upload itself is unaffected.
        logger.warning(f"Could not delete tag {uid} of a deferred chunk upload; it stays in Bee: {exc_text(e)}")


def _spawn_chunk_tag_delete(uid: int) -> None:
    """Delete a cancelled upload's tag in a task outside the request."""
    async def run() -> None:
        from app.services import bee_gate
        bee_gate.enter_background()
        await _delete_chunk_tag(uid)

    try:
        task = asyncio.get_running_loop().create_task(run())
    except RuntimeError as e:
        logger.warning(f"Could not schedule the delete of tag {uid}; it stays in Bee: {exc_text(e)}")
        return
    _chunk_tag_delete_tasks.add(task)
    task.add_done_callback(_chunk_tag_delete_tasks.discard)


async def upload_chunk_to_swarm(
    chunk_bytes: bytes,
    marshaled_stamp: str,
    deferred: bool = False
) -> str:
    """
    Forwards a single PRE-STAMPED chunk to the Swarm network via Bee's POST /chunks.

    Unlike upload_data_to_swarm (which uses a node-owned batch via Swarm-Postage-Batch-Id),
    this passes the client-supplied marshaled postage stamp in the Swarm-Postage-Stamp
    header and does NOT send a batch-id header. This lets a client that owns a postage
    batch stamp its own chunks locally and use the gateway purely as a forwarder. The
    gateway does not verify the stamp signature/owner — the Bee node does.

    Args:
        chunk_bytes: The raw chunk (8-byte span prefix + up to 4096 bytes of payload).
        marshaled_stamp: Hex-encoded 113-byte marshaled postage stamp
                         (batchID[0:32] + index[32:40] + timestamp[40:48] + signature[48:113]).
        deferred: If True, deferred upload (local first, async sync). If False (default),
                  direct upload (chunk pushed to the network for immediate availability).
                  A deferred upload creates a Bee tag first and deletes it afterwards:
                  Bee defers a pre-stamped chunk only when Swarm-Tag is sent (#818).
                  If the tag cannot be created the chunk is not sent: the Bee error
                  (or BeeBusyError from the gate) or a BeeResponseError for a
                  response without a uid is raised, which the endpoint answers
                  with 502, 503 BEE_BUSY or 500, refunding the debit.

    Returns:
        The Swarm reference hash of the uploaded chunk.

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails.
        ValueError: If the response is malformed or missing the reference.
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "chunks")
    headers = {
        "Content-Type": "application/octet-stream",
        "Swarm-Postage-Stamp": marshaled_stamp,
        # Bee ignores this header on POST /chunks; it defers only when
        # Swarm-Tag names an existing tag (#818).
        "Swarm-Deferred-Upload": str(deferred).lower(),
    }

    # A deferred chunk needs its own tag. When an upload fails, Bee's cleanup
    # deletes the tag's chunks still waiting to be pushed that were stored
    # since that session started; with a shared tag those include other
    # requests' chunks. A failure to create the tag fails the upload, with no
    # direct fallback.
    tag_uid = await _create_chunk_tag() if deferred else None
    if tag_uid is not None:
        headers["Swarm-Tag"] = str(tag_uid)

    try:
        client = get_client()
        try:
            response = await client.post(api_url, content=chunk_bytes, headers=headers,
                                         timeout=CHUNK_UPLOAD_TIMEOUT_SECONDS)
        except BaseException as e:
            if tag_uid is not None and not isinstance(e, Exception):
                # Cancelled: an anyio cancel scope would cancel an inline
                # delete too, so it runs as a task of its own.
                _spawn_chunk_tag_delete(tag_uid)
                tag_uid = None
            raise
        finally:
            if tag_uid is not None:
                await _delete_chunk_tag(tag_uid)
        response.raise_for_status()

        response_json = response.json()
        reference = response_json.get("reference")
        if not reference:
            raise ValueError("API Response missing 'reference' from chunk upload")

        logger.info(f"Successfully forwarded chunk to Swarm with reference: {reference}")
        return reference

    except httpx2.HTTPError as e:
        _record_bee_error("chunk_upload")
        logger.error(f"Error forwarding chunk to Swarm API ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing chunk upload response: {exc_text(e)}")
        raise ValueError(f"Could not parse chunk upload response: {e}") from e


class DownloadTooLargeError(Exception):
    """The referenced content exceeds MAX_DOWNLOAD_SIZE_MB."""

    def __init__(self, limit_bytes: int):
        super().__init__(f"Content exceeds the {limit_bytes} byte download limit")
        self.limit_bytes = limit_bytes


class CollectionPathNotFound(FileNotFoundError):
    """Bee found the collection but no file at the requested path (#700).

    Bee answers 404 `path address not found` only when it could read the
    manifest and the path is not in it. Every other 404 (a reference that does
    not exist, or one that is not a collection) stays a plain FileNotFoundError.
    """


class ContentUnavailableError(Exception):
    """No peer delivered the content to Bee, and none answered that it cannot (#817).

    Bee 2.8.4+ answers 503 "content could not be retrieved because no usable
    peer was available" (Bee v2.8.5 pkg/api/bzz.go:722 and :812); 2.8.1 sent
    404. Bee v2.8.5 sends it when retrieval runs out of peers and no peer
    answered that it cannot deliver the chunk: no peer was available, or the
    peers asked failed in another way (a timeout, an invalid chunk at
    pkg/retrieval/retrieval.go:376, accounting at :381). It does not mean "not
    found": when retrieval fails and any peer answered that it cannot deliver
    the chunk, Bee answers 404 instead (retrieval.go:219-225), and as the API
    origin it also answers 404 after 32 failed peers (retrieval.go:134, :184,
    :300). A peer that failed is skipped for that chunk for 1 minute
    (retrieval.go:132, :292).
    Not an httpx2.HTTPError, and not counted in gateway_bee_api_errors_total,
    like the 404 Bee 2.8.1 sent for the same case.
    """


async def _read_small(response, limit: int = 4096) -> bytes:
    """At most about `limit` bytes of an error body (Bee's are small JSON)."""
    text = b""
    async for chunk in response.aiter_bytes():
        text += chunk
        if len(text) > limit:
            break
    return text


async def _fetch_bzz(api_url: str, reference: str) -> Tuple[bytes, "httpx2.Headers"]:
    """GET a bzz URL with the download size limit and deadline.

    Streams the body and stops once it exceeds MAX_DOWNLOAD_SIZE_MB, so an
    arbitrarily large reference cannot be pulled into memory (#353). One
    deadline (DOWNLOAD_TIMEOUT_SECONDS) covers the whole transfer.

    Returns the body and Bee's response headers.
    """
    limit = settings.MAX_DOWNLOAD_SIZE_MB * 1024 * 1024

    async def fetch() -> Tuple[bytes, "httpx2.Headers"]:
        client = get_client()
        # identity: the limit must apply to the bytes held in memory, and a
        # compressed response would be inflated chunk by chunk before counting.
        async with client.stream("GET", api_url, timeout=60,
                                 headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code == 404:
                text = await _read_small(response)
                if b"path address not found" in text:
                    raise CollectionPathNotFound(f"No file at that path in collection {reference}")
                raise FileNotFoundError(f"Data not found on Swarm at reference {reference}")
            if response.status_code == 503:
                # Only Bee's "no usable peer" 503; any other 503 (for example
                # "Node is syncing") stays an HTTP error (502).
                if b"no usable peer" in await _read_small(response):
                    raise ContentUnavailableError(
                        f"No usable peer to retrieve {reference} from Swarm")
            response.raise_for_status()

            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > limit:
                raise DownloadTooLargeError(limit)

            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > limit:
                    raise DownloadTooLargeError(limit)
                body += chunk
            return bytes(body), response.headers

    try:
        # One deadline for the whole transfer: httpx2 timeouts apply per read.
        return await asyncio.wait_for(fetch(), timeout=settings.DOWNLOAD_TIMEOUT_SECONDS)
    except httpx2.HTTPError as e:
        _record_bee_error("download")
        logger.error(f"Error downloading data from Swarm API ({api_url}): {exc_text(e)}")
        raise


async def download_data_from_swarm(reference: str) -> bytes:
    """
    Downloads data from the Swarm network using a reference hash.

    Streams the body and stops once it exceeds MAX_DOWNLOAD_SIZE_MB, so an
    arbitrarily large reference cannot be pulled into memory (#353).

    Args:
        reference: The Swarm reference hash of the data to download

    Returns:
        The downloaded data as bytes

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        FileNotFoundError: If the data is not found (404)
        ContentUnavailableError: Bee found no usable peer to retrieve it (503)
        DownloadTooLargeError: If the content exceeds the download limit
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), f"bzz/{reference.lower()}")
    content, _ = await _fetch_bzz(api_url, reference)
    logger.info(f"Successfully downloaded {len(content)} bytes from Swarm reference: {reference}")
    return content


class CollectionFile(NamedTuple):
    content: bytes
    content_type: Optional[str]          # Bee's Content-Type, as sent (may be empty)
    content_disposition: Optional[str]   # Bee's Content-Disposition, as sent


async def download_collection_file(reference: str, segments: List[str],
                                   directory: bool = False) -> CollectionFile:
    """Download one file of a collection: Bee's `bzz/{reference}/{path}` (#700).

    `segments` are the path's segments, already validated by the caller; each
    is percent-encoded here, so a name with spaces, `#`, `?` or `%` reaches Bee
    as that name. `directory=True` keeps a trailing slash, which makes Bee
    serve that directory's index document (measured on Bee 2.8.1: Bee applies
    the collection's index document to every directory).

    Same size limit and deadline as download_data_from_swarm.

    Raises:
        CollectionPathNotFound: the collection has no file at that path
        FileNotFoundError: any other 404 (unknown reference, not a collection)
        ContentUnavailableError: Bee found no usable peer to retrieve it (503)
        DownloadTooLargeError, httpx2.HTTPError, asyncio.TimeoutError
    """
    path = "/".join(quote(s, safe="") for s in segments)
    if directory:
        path += "/"
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), f"bzz/{reference.lower()}/{path}")
    content, headers = await _fetch_bzz(api_url, reference)
    logger.info(f"Downloaded {len(content)} bytes from collection {reference}")
    return CollectionFile(content, headers.get("content-type"), headers.get("content-disposition"))


# Short cache so frequent /health calls don't hammer the Bee node.
_node_status_cache: Dict[str, Any] = {"data": None, "ts": 0.0}
NODE_STATUS_TTL_SECONDS = 15

# Read-only Bee diagnostic endpoints polled for the /health summary. Fetched
# concurrently, and the whole summary is cached above, so the added endpoints
# cost one round-trip per cache miss rather than per request.
NODE_STATUS_ENDPOINTS = ("topology", "status", "health", "addresses", "chainstate")

# Advisory warning thresholds. Deliberately module-level constants rather than
# settings — they need no per-environment tuning, so they require no deploy.yml
# or GitHub Environment wiring.
LOW_PEER_WARN_THRESHOLD = 50   # connected peers below this is worth flagging
CHAIN_LAG_WARN_BLOCKS = 100    # blocks behind the chain tip before flagging


async def _fetch_bee_json(client, endpoint: str) -> Dict[str, Any]:
    """GET one Bee diagnostic endpoint, returning {} on any failure.

    Each endpoint is independent: one unavailable endpoint degrades that section
    of the summary rather than losing the whole thing.
    """
    url = urljoin(str(settings.SWARM_BEE_API_URL), endpoint)
    try:
        resp = await client.get(url, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.debug(f"Bee diagnostic fetch failed ({endpoint}): {exc_text(e)}")
        return {}


async def get_node_status_summary(use_cache: bool = True) -> Dict[str, Any]:
    """
    Summarize the Bee node's connectivity/health for the gateway /health endpoint.

    Surfaces the signals that determine whether the node can actually push chunks to
    the network: networkAvailability (Available/Unavailable/Unknown — set by Bee from
    outbound dial results), connected peer count, mode, and reserve/radius. This lets
    a client see node health directly from the gateway, without a slow cross-node
    retrieval probe.

    Also reports node identity and build (`overlay`, `version`, `api_version`) and
    chain-sync position (`last_synced_block`, `chain_tip`, `chain_sync_lag_blocks`),
    so an operator can diagnose the node without LAN access to its API.

    Returns a dict with a `healthy` boolean, an `api_reachable` boolean (#589) and
    human-readable `warnings`. Never raises.
    """
    now = time.time()
    if use_cache and _node_status_cache["data"] is not None and (now - _node_status_cache["ts"]) < NODE_STATUS_TTL_SECONDS:
        return _node_status_cache["data"]

    fetched: Dict[str, Dict[str, Any]] = {ep: {} for ep in NODE_STATUS_ENDPOINTS}
    try:
        client = get_client()
        results = await asyncio.gather(
            *[_fetch_bee_json(client, ep) for ep in NODE_STATUS_ENDPOINTS],
            return_exceptions=True,
        )
        for endpoint, result in zip(NODE_STATUS_ENDPOINTS, results):
            if isinstance(result, dict):
                fetched[endpoint] = result
    except Exception as e:
        logger.warning(f"Failed to fetch Bee node status: {exc_text(e)}")

    topo = fetched["topology"]
    status = fetched["status"]
    bee_health = fetched["health"]
    addresses = fetched["addresses"]
    chainstate = fetched["chainstate"]

    na = topo.get("networkAvailability")
    warming = status.get("isWarmingUp")
    bee_status = bee_health.get("status")

    # Chain sync lag: a node behind the tip may hold stale postage batch state.
    last_synced = status.get("lastSyncedBlock")
    chain_tip = chainstate.get("chainTip")
    chain_lag = None
    if isinstance(last_synced, int) and isinstance(chain_tip, int) and chain_tip >= last_synced:
        chain_lag = chain_tip - last_synced

    summary: Dict[str, Any] = {
        "mode": status.get("beeMode"),
        "version": bee_health.get("version"),
        "api_version": bee_health.get("apiVersion"),
        "bee_status": bee_status,
        "overlay": addresses.get("overlay"),
        "connected_peers": status.get("connectedPeers", topo.get("connected")),
        "population": topo.get("population"),
        "depth": topo.get("depth"),
        "reachability": topo.get("reachability"),
        "network_availability": na,
        "neighborhood_size": status.get("neighborhoodSize"),
        "storage_radius": status.get("storageRadius"),
        "committed_depth": status.get("committedDepth"),
        "reserve_size": status.get("reserveSize"),
        "reserve_size_within_radius": status.get("reserveSizeWithinRadius"),
        "pullsync_rate": status.get("pullsyncRate"),
        "batch_commitment": status.get("batchCommitment"),
        "last_synced_block": last_synced,
        "chain_tip": chain_tip,
        "chain_sync_lag_blocks": chain_lag,
        "warming_up": warming,
    }

    warnings = []
    if not topo and not status:
        # /topology and /status are gated behind Bee's startup: it answers them
        # with 503 "Node is syncing" until it has replayed the postage snapshot,
        # which takes minutes on a cold start. /health and /addresses answer
        # immediately. So "these two are empty" means one of two very different
        # things, and reporting the wrong one sends an operator to debug
        # connectivity that is fine.
        reachable = bool(bee_status or summary.get("overlay"))
        if reachable:
            warnings.append(
                "Bee node is still starting up — it is reachable but not yet "
                "serving topology/status"
            )
        else:
            warnings.append("could not query the Bee node (topology/status unavailable)")
        # Unchanged either way: a node that cannot report its topology must not
        # be asserted healthy, whichever of the two reasons applies.
        summary["healthy"] = False
    else:
        if na is not None and na != "Available":
            warnings.append(
                f"network availability is '{na}' — the node may not reach the storer "
                "network; uploads can report success without propagating"
            )
        peers = summary["connected_peers"]
        if isinstance(peers, int) and peers < LOW_PEER_WARN_THRESHOLD:
            warnings.append(
                f"connected peer count is low ({peers} < {LOW_PEER_WARN_THRESHOLD}) — "
                "the node may not reach the neighborhoods it needs to push to"
            )
        if chain_lag is not None and chain_lag > CHAIN_LAG_WARN_BLOCKS:
            warnings.append(
                f"node is {chain_lag} blocks behind the chain tip — postage batch "
                "state may be stale"
            )
        if bee_status is not None and bee_status != "ok":
            warnings.append(f"Bee reports status '{bee_status}'")
        if warming:
            warnings.append("node is warming up")
        # Unchanged from #238 on purpose: only a definitive network signal (or
        # warmup) flips `healthy`. The warnings above are advisory, so container
        # healthchecks stay stable.
        summary["healthy"] = (na == "Available") and not bool(warming)
    summary["warnings"] = warnings
    # Whether the Bee API answered at all (#589). False only when none of
    # /health, /addresses, /topology and /status answered: the node cannot be
    # reached, which /health reports as `degraded`. A node that is still
    # starting up answers /health and /addresses, so it counts as reachable.
    summary["api_reachable"] = bool(topo or status or bee_status or summary.get("overlay"))

    _node_status_cache["data"] = summary
    _node_status_cache["ts"] = now
    return summary


async def get_wallet_info() -> Dict[str, Any]:
    """
    Fetches complete wallet information from the configured Swarm Bee node.

    Returns:
        Dictionary containing wallet address, BZZ balance, and other wallet data

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed or missing expected fields
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "wallet")
    try:
        client = get_client()
        response = await client.get(api_url, timeout=10)
        response.raise_for_status()

        response_json = response.json()
        wallet_address = response_json.get("walletAddress")
        bzz_balance = response_json.get("bzzBalance")

        if not wallet_address:
            raise ValueError("API Response missing 'walletAddress' field")

        logger.info(f"Successfully retrieved wallet info: {wallet_address}, balance: {bzz_balance}")
        return response_json

    except httpx2.HTTPError as e:
        _record_bee_error("wallet")
        logger.error(f"Error fetching wallet info from Swarm API ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing wallet response: {exc_text(e)}")
        raise ValueError(f"Could not parse wallet response: {e}") from e


async def get_wallet_address() -> str:
    """
    Fetches the wallet address from the configured Swarm Bee node.

    Deprecated: Use get_wallet_info() for full wallet data including balance.

    Returns:
        The wallet address of the Bee node

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed or missing expected fields
    """
    wallet_info = await get_wallet_info()
    return wallet_info["walletAddress"]


async def get_chequebook_balance() -> Dict[str, Any]:
    """
    Fetches the chequebook balance information from the configured Swarm Bee node.

    Returns:
        Dictionary containing totalBalance and availableBalance

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed or missing expected fields
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "chequebook/balance")
    try:
        client = get_client()
        response = await client.get(api_url, timeout=10)
        response.raise_for_status()

        response_json = response.json()
        available_balance = response_json.get("availableBalance")

        if available_balance is None:
            raise ValueError("API Response missing 'availableBalance' field")

        logger.info(f"Successfully retrieved chequebook balance: {available_balance}")
        return response_json

    except httpx2.HTTPError as e:
        logger.error(f"Error fetching chequebook balance from Swarm API ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing chequebook balance response: {exc_text(e)}")
        raise ValueError(f"Could not parse chequebook balance response: {e}") from e


async def get_chequebook_info() -> Dict[str, Any]:
    """
    Fetches complete chequebook information including address and balance.

    Returns:
        Dictionary containing chequebook address and balance information

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed or missing expected fields
    """
    try:
        # Get chequebook address
        client = get_client()
        address_api_url = urljoin(str(settings.SWARM_BEE_API_URL), "chequebook/address")
        address_response = await client.get(address_api_url, timeout=10)
        address_response.raise_for_status()
        address_json = address_response.json()
        chequebook_address = address_json.get("chequebookAddress")

        if not chequebook_address:
            raise ValueError("API Response missing 'chequebookAddress' field")

        # Get chequebook balance
        balance_info = await get_chequebook_balance()

        # Combine the information
        chequebook_info = {
            "chequebookAddress": chequebook_address,
            "availableBalance": balance_info.get("availableBalance"),
            "totalBalance": balance_info.get("totalBalance")
        }

        logger.info(f"Successfully retrieved chequebook info: {chequebook_address}, available: {balance_info.get('availableBalance')}")
        return chequebook_info

    except httpx2.HTTPError as e:
        logger.error(f"Error fetching chequebook info from Swarm API: {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing chequebook info: {exc_text(e)}")
        raise ValueError(f"Could not parse chequebook info: {e}") from e


async def get_chequebook_address() -> str:
    """
    Fetches the chequebook address from the configured Swarm Bee node.

    Deprecated: Use get_chequebook_info() for full chequebook data including balance.

    Returns:
        The chequebook address of the Bee node

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed or missing expected fields
    """
    chequebook_info = await get_chequebook_info()
    return chequebook_info["chequebookAddress"]


async def get_chainstate() -> Dict[str, Any]:
    """
    Fetches chainstate information from the configured Swarm Bee node.
    This includes the current price per chunk per block.

    Returns:
        Dictionary containing chainTip, block, totalAmount, and currentPrice

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed or missing expected fields
    """
    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "chainstate")
    try:
        client = get_client()
        response = await client.get(api_url, timeout=10)
        response.raise_for_status()

        response_json = response.json()
        current_price = response_json.get("currentPrice")

        if current_price is None:
            raise ValueError("API Response missing 'currentPrice' field")

        logger.info(f"Successfully retrieved chainstate: currentPrice={current_price}")
        return response_json

    except httpx2.HTTPError as e:
        logger.error(f"Error fetching chainstate from Swarm API ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing chainstate response: {exc_text(e)}")
        raise ValueError(f"Could not parse chainstate response: {e}") from e


def calculate_stamp_amount(duration_hours: int, current_price,
                           minimum_validity_blocks=None) -> int:
    """
    Calculates the amount needed for a stamp based on desired duration.

    Formula: amount = currentPrice * duration_in_blocks
    Gnosis chain has ~5 second block time, so 720 blocks per hour.

    Args:
        duration_hours: Desired stamp duration in hours
        current_price: Current price per chunk per block (from chainstate).
                       Accepts int or str since the Bee API returns this as a string.
        minimum_validity_blocks: Bee's minimumValidityBlocks from /chainstate,
                       when known. Used to guarantee the amount clears the floor
                       Bee actually enforces rather than one inferred here.

    Returns:
        The amount in PLUR needed for the stamp

    Raises:
        ValueError: If current_price cannot be converted to a positive integer
    """
    price = int(current_price)
    if price <= 0:
        raise ValueError(f"Current price must be positive, got {price}")

    duration_blocks = duration_hours * BLOCKS_PER_HOUR

    # Bee re-evaluates currentPrice when it executes the purchase, and the price
    # moves (observed 41516 -> 77610 within an hour). An amount calculated at one
    # price can be short by the time Bee validates it, so carry a margin.
    amount = int(price * duration_blocks * (1 + AMOUNT_MARGIN_FRACTION))

    # Bee also enforces a hard floor of currentPrice * minimumValidityBlocks and
    # requires the amount to be STRICTLY greater. minimumValidityBlocks is 17280,
    # exactly 24 * 720, so an exact calculation for the documented 24h minimum
    # lands precisely on the floor and is always rejected. Derive the floor from
    # the value Bee reports rather than assuming our own constants match it.
    if minimum_validity_blocks:
        floor = price * int(minimum_validity_blocks)
        amount = max(amount, int(floor * (1 + AMOUNT_MARGIN_FRACTION)))

    return amount


SECONDS_PER_BLOCK = 3600 / BLOCKS_PER_HOUR


def _utc_iso(seconds_from_now: int) -> str:
    """UTC timestamp in the form 2026-09-25T10:00:00Z."""
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=seconds_from_now)
    return t.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def expiry_from_amount(amount: int, current_price) -> Optional[str]:
    """When a batch funded with `amount` PLUR per chunk runs out at today's price.

    An estimate: it assumes Gnosis's 5 s blocks and today's price, which moves;
    top-ups extend it. None if it cannot be computed.
    """
    try:
        price = int(current_price)
        if price <= 0:
            return None
        return _utc_iso(int(int(amount) / price * SECONDS_PER_BLOCK))
    except Exception:
        return None


async def get_batch_expiry(batch_id: str, timeout: float = 1.0) -> Optional[str]:
    """When a batch held by this node runs out, from its current TTL (#383).

    Best effort, bounded to `timeout` seconds in total so it never holds up the
    response it decorates; None if unknown. The TTL is Bee's own estimate at
    the current price, so it can move.
    """
    async def lookup() -> Optional[str]:
        client = get_client()
        url = urljoin(str(settings.SWARM_BEE_API_URL), f"stamps/{batch_id.lower()}")
        response = await client.get(url, timeout=timeout)
        if response.status_code != 200:
            return None
        ttl = coerce_int(response.json().get("batchTTL"), 0)
        return _utc_iso(ttl) if ttl > 0 else None

    try:
        return await asyncio.wait_for(lookup(), timeout=timeout)
    except Exception:
        return None


def calculate_stamp_total_cost(amount: int, depth: int) -> int:
    """
    Calculates the total BZZ cost for a stamp based on amount and depth.

    Formula: totalCost = amount * 2^depth

    Args:
        amount: The amount per chunk (in PLUR)
        depth: The stamp depth (determines storage size)

    Returns:
        The total cost in PLUR
    """
    return amount * (2 ** depth)


# BZZ is denominated in PLUR on chain.
#
# Defined here, in the lowest layer, and imported by everything else that needs
# it. There were five separate copies of this constant and two of the function
# before #102 — app/x402/pricing.py, app/x402/preflight.py,
# app/services/gnosis_chain.py, app/api/endpoints/stamps_for_owner.py and this
# module. They all agreed, but nothing made them agree, and a single one drifting
# would have produced wrong money arithmetic in one place and not the others.
#
# Named rather than inlined so callers needing a cost in BZZ can convert it
# themselves rather than reading it out of check_sufficient_funds' response: a
# partial mock of that function omitting a key should not be able to turn a
# spending limit into a 500.
PLUR_PER_BZZ = 10 ** 16


def plur_to_bzz(plur: int) -> float:
    """Convert an on-chain PLUR amount to BZZ."""
    return plur / PLUR_PER_BZZ


async def check_sufficient_funds(required_plur: int) -> Dict[str, Any]:
    """
    Checks if the wallet has sufficient BZZ funds for a stamp purchase.

    Args:
        required_plur: Required amount in PLUR (1 BZZ = 10^16 PLUR)

    Returns:
        Dictionary with:
            - sufficient: bool indicating if funds are available
            - wallet_balance_plur: current wallet balance in PLUR
            - wallet_balance_bzz: current wallet balance in BZZ
            - required_plur: required amount in PLUR
            - required_bzz: required amount in BZZ
            - shortfall_bzz: amount missing (if insufficient)

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
    """
    wallet_info = await get_wallet_info()
    wallet_balance_plur = int(wallet_info.get("bzzBalance", 0))

    wallet_balance_bzz = plur_to_bzz(wallet_balance_plur)
    required_bzz = plur_to_bzz(required_plur)

    sufficient = wallet_balance_plur >= required_plur
    shortfall_bzz = 0.0 if sufficient else required_bzz - wallet_balance_bzz

    return {
        "sufficient": sufficient,
        "wallet_balance_plur": wallet_balance_plur,
        "wallet_balance_bzz": wallet_balance_bzz,
        "required_plur": required_plur,
        "required_bzz": required_bzz,
        "shortfall_bzz": shortfall_bzz
    }


# Leading bytes of the compressed formats tarfile's 'r:*' used to unpack. Only
# consulted after the archive failed to parse as a plain tar, so a plain tar
# whose first file happens to be called "BZh..." is never mistaken for one.
_COMPRESSED_MAGIC = (
    (b"\x1f\x8b", "gzip"),
    (b"BZh", "bzip2"),
    (b"\xfd7zXZ\x00", "xz"),
    (b"\x28\xb5\x2f\xfd", "zstd"),
)


class TarRefused(ValueError):
    """The manifest archive was refused. `code` is None for the two refusals
    that predate #694, which keep their plain-text `detail`."""

    def __init__(self, message: str, code: Optional[str] = None, status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


# Extension headers allowed in front of one entry. GNU tar writes at most two
# (a long name and a long link name), a PAX writer one.
_MAX_EXTENSION_HEADERS_PER_ENTRY = 4
# One global PAX header of at most this many bytes is accepted per archive.
# git archive writes one (52 bytes, the commit id); GNU tar, bsdtar and
# Python's tarfile write none unless asked to.
_MAX_GLOBAL_HEADER_BYTES = 512


def _bounded_tarinfo(max_extended_header_bytes: int):
    """A TarInfo subclass that refuses what tarfile would otherwise read
    without a bound (#694). Its methods are tarfile's own hooks for each
    header type (CPython 3.12): _proc_member dispatches, _proc_pax reads PAX
    extended ('x', Solaris 'X') and global ('g') headers, _proc_gnulong reads
    GNU long names and long link names ('L', 'K'), _proc_sparse and the
    _proc_gnusparse_* methods read sparse maps.

    tarfile copies a global PAX header into every later entry, so its cost
    multiplies by the entry count: only one is accepted, of at most
    _MAX_GLOBAL_HEADER_BYTES. One class per call, so the counters belong to
    one archive."""
    import tarfile

    extension_types = (tarfile.XHDTYPE, tarfile.SOLARIS_XHDTYPE, tarfile.XGLTYPE,
                       tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK)

    def refuse(message):
        raise TarRefused(message, code="TAR_EXTENDED_HEADER_REFUSED")

    class BoundedTarInfo(tarfile.TarInfo):
        chain = 0          # extension headers read since the last complete entry
        global_headers = 0

        def _proc_member(self, tarfile_):
            if self.type in extension_types:
                if self.type == tarfile.XGLTYPE:
                    BoundedTarInfo.global_headers += 1
                    if (BoundedTarInfo.global_headers > 1
                            or self.size > _MAX_GLOBAL_HEADER_BYTES):
                        refuse(f"A TAR archive may carry one global PAX header of at most "
                               f"{_MAX_GLOBAL_HEADER_BYTES} bytes.")
                if self.size > max_extended_header_bytes:
                    refuse(f"A TAR extended header is larger than "
                           f"{max_extended_header_bytes} bytes.")
                BoundedTarInfo.chain += 1
                if BoundedTarInfo.chain > _MAX_EXTENSION_HEADERS_PER_ENTRY:
                    refuse(f"A TAR entry has more than "
                           f"{_MAX_EXTENSION_HEADERS_PER_ENTRY} extended headers.")
            return super()._proc_member(tarfile_)

        def _proc_sparse(self, tarfile_):
            refuse("Sparse TAR entries are not accepted.")

        def _proc_gnusparse_00(self, *args):
            refuse("Sparse TAR entries are not accepted.")

        def _proc_gnusparse_01(self, *args):
            refuse("Sparse TAR entries are not accepted.")

        def _proc_gnusparse_10(self, *args):
            refuse("Sparse TAR entries are not accepted.")

    return BoundedTarInfo


class TarSummary(NamedTuple):
    """What inspect_tar learned in its one pass."""
    file_count: int
    # The `wanted` paths that name a regular file in the archive.
    found: frozenset = frozenset()


def collection_path(member_name: str) -> str:
    """The path Bee stores a tar entry under in a collection.

    Bee 2.8.1 cleans each entry name like Go's filepath.Clean, so
    `./index.html` is stored as `index.html` (measured, #700) and
    `a//b/../index.html` as `a/index.html`. An entry whose name starts with `/` keeps it, and Bee
    serves no path for it (measured), so it never matches a wanted name.
    """
    import posixpath
    cleaned = posixpath.normpath(member_name)
    if cleaned.startswith("//"):
        cleaned = "/" + cleaned.lstrip("/")
    return cleaned


def inspect_tar(
    tar_bytes: bytes,
    max_members: Optional[int] = None,
    max_path_bytes: Optional[int] = None,
    max_path_depth: Optional[int] = None,
    max_extended_header_bytes: Optional[int] = None,
    wanted: Iterable[str] = (),
) -> TarSummary:
    """Validate a manifest TAR archive in one streaming pass and count its files.

    Only an uncompressed tar is accepted (#694). With tarfile's 'r:*' a small
    gzip or xz archive could unpack to millions of entries, and getmembers()
    held them all: a 300 KB upload took the gateway down before payment. Bee's
    collection upload reads the body with Go's archive/tar and does not
    decompress it, so a compressed archive is not a collection Bee can read.

    Entries are read one at a time with next(), nothing is kept between them
    (tarfile's member list is cleared), and the pass stops at the first one
    over a limit. Entry data is never read. Extension headers are bounded by
    _bounded_tarinfo: no global PAX header, no sparse entries, each extended
    header at most max_extended_header_bytes, at most a few per entry.

    `wanted` are collection paths (index and error documents, #700) to look
    for: the result's `found` holds those that name a regular file, the only
    kind Bee stores. Only the wanted set is kept, never the member names.

    Synchronous and CPU-bound: call it off the event loop.

    Returns:
        TarSummary: the number of regular files, and the wanted paths found.

    Raises:
        TarRefused: compressed, not a tar, no files, a refused extension
            header, or over a limit.
    """
    import io
    import tarfile

    if max_members is None:
        max_members = settings.MANIFEST_MAX_MEMBERS
    if max_path_bytes is None:
        max_path_bytes = settings.MANIFEST_MAX_PATH_BYTES
    if max_path_depth is None:
        max_path_depth = settings.MANIFEST_MAX_PATH_DEPTH
    if max_extended_header_bytes is None:
        max_extended_header_bytes = settings.MANIFEST_MAX_EXTENDED_HEADER_BYTES
    bounded = _bounded_tarinfo(max_extended_header_bytes)
    wanted = frozenset(wanted)
    found = set()

    members = 0
    files = 0
    content_bytes = 0
    try:
        # 'r:' is a plain tar only; it never decompresses.
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:", tarinfo=bounded) as tar:
            while True:
                member = tar.next()
                # next() keeps every entry in tar.members; nothing here needs them.
                tar.members.clear()
                bounded.chain = 0
                if member is None:
                    break
                members += 1
                if members > max_members:
                    raise TarRefused(
                        f"TAR archive has more than {max_members} entries.",
                        code="TAR_TOO_MANY_ENTRIES",
                    )
                path_bytes = len(member.name.encode("utf-8", "surrogateescape"))
                if path_bytes > max_path_bytes:
                    raise TarRefused(
                        f"A TAR entry path is longer than {max_path_bytes} bytes.",
                        code="TAR_PATH_TOO_LONG",
                    )
                depth = len([p for p in member.name.split("/") if p])
                if depth > max_path_depth:
                    raise TarRefused(
                        f"A TAR entry path is deeper than {max_path_depth} levels.",
                        code="TAR_PATH_TOO_DEEP",
                    )
                if member.isfile():
                    files += 1
                    if wanted:
                        name = collection_path(member.name)
                        if name in wanted:
                            found.add(name)
                    # A plain tar holds its content, so the sizes can only add
                    # up to more than the upload when a header declares a size
                    # the archive does not carry (a PAX "size" record, say).
                    content_bytes += member.size
                    if content_bytes > len(tar_bytes):
                        raise TarRefused(
                            "TAR entries declare more content than the archive holds.",
                            code="TAR_CONTENT_TOO_LARGE",
                        )
    except tarfile.TarError as e:
        if members == 0:
            for magic, kind in _COMPRESSED_MAGIC:
                if tar_bytes.startswith(magic):
                    raise TarRefused(
                        f"Compressed TAR archives ({kind}) are not accepted. "
                        "Upload an uncompressed tar (tar -cf).",
                        code="TAR_COMPRESSED",
                    ) from None
        raise TarRefused(f"Invalid TAR archive: {e}") from None
    if files == 0:
        raise TarRefused("TAR archive contains no files")
    return TarSummary(files, frozenset(found))


async def upload_collection_to_swarm(
    tar_data: bytes,
    stamp_id: str,
    deferred: bool = False,
    redundancy_level: Optional[int] = None,
    index_document: Optional[str] = None,
    error_document: Optional[str] = None,
) -> str:
    """
    Uploads a TAR archive as a collection/manifest to the Swarm network.

    The TAR is uploaded with the Swarm-Collection header, which causes Bee to
    create a manifest that maps file paths to their individual Swarm references.

    Args:
        tar_data: The TAR archive data as bytes
        stamp_id: The postage stamp batch ID to use for the upload
        deferred: If True, use deferred upload mode (data goes to local node first,
                  then syncs to network asynchronously). If False (default), use direct
                  upload mode (chunks uploaded directly to network, ensuring immediate availability).
        redundancy_level: Erasure coding level (0-4). If None, uses DEFAULT_REDUNDANCY_LEVEL (2).
                         0=none, 1=medium, 2=strong, 3=insane, 4=paranoid
        index_document: Sent as Swarm-Index-Document when set (#700): Bee serves
                        it for the collection root and for every directory.
        error_document: Sent as Swarm-Error-Document when set: Bee serves it,
                        with status 200, for a path the collection lacks.

    Returns:
        The Swarm manifest reference hash

    Raises:
        httpx2.HTTPError: If the HTTP request to the Swarm API fails
        ValueError: If the response is malformed, missing expected fields, or redundancy level invalid
    """
    # Determine and validate redundancy level
    effective_redundancy = redundancy_level if redundancy_level is not None else DEFAULT_REDUNDANCY_LEVEL
    validate_redundancy_level(effective_redundancy)

    api_url = urljoin(str(settings.SWARM_BEE_API_URL), "bzz")
    headers = {
        "Swarm-Postage-Batch-Id": stamp_id.lower(),
        "Content-Type": "application/x-tar",
        "Swarm-Collection": "true",
        "Swarm-Redundancy-Level": str(effective_redundancy),
        "Swarm-Deferred-Upload": str(deferred).lower()
    }
    if index_document:
        headers["Swarm-Index-Document"] = index_document
    if error_document:
        headers["Swarm-Error-Document"] = error_document

    try:
        # Use longer timeout for collections (may contain many files)
        client = get_client()
        response = await client.post(api_url, content=tar_data, headers=headers,
                                     timeout=COLLECTION_UPLOAD_TIMEOUT_SECONDS)
        response.raise_for_status()

        response_json = response.json()
        reference = response_json.get("reference")
        if not reference:
            raise ValueError("API Response missing 'reference' from collection upload")

        logger.info(f"Successfully uploaded collection to Swarm with manifest reference: {reference}")
        return reference

    except httpx2.HTTPError as e:
        logger.error(f"Error uploading collection to Swarm API ({api_url}): {exc_text(e)}")
        raise
    except (ValueError, KeyError) as e:
        logger.error(f"Error parsing collection upload response: {exc_text(e)}")
        raise ValueError(f"Could not parse collection upload response: {e}") from e


class StampValidationError(Exception):
    """Raised when stamp validation fails (e.g., stamp is full or not usable)."""

    def __init__(
        self,
        message: str,
        status: str,
        utilization_percent: Optional[float] = None,
        code: Optional[str] = None,
        suggestion: Optional[str] = None,
        stamp_data: Optional[Dict[str, Any]] = None
    ):
        self.message = message
        self.status = status  # "full", "critical", "warning", "not_found", "not_usable", "not_local", "expired"
        self.utilization_percent = utilization_percent
        self.code = code or status.upper().replace("_", "_")  # e.g., "NOT_USABLE"
        self.suggestion = suggestion or ""
        self.stamp_data = stamp_data  # Full stamp data for structured error response
        super().__init__(self.message)


# TTL threshold constants
TTL_THRESHOLD_EXPIRED = 0          # 0 seconds - stamp is expired
TTL_THRESHOLD_LOW = 3600           # 1 hour - warn about low TTL


async def _get_local_stamp_processed(stamp_id: str) -> Optional[Dict[str, Any]]:
    """One batch as the connected node sees it, in the processed-stamp shape.

    A single GET /stamps/{id} rather than the whole network's /batches list.
    Returns None when the node does not hold the batch.
    """
    client = get_client()
    url = urljoin(str(settings.SWARM_BEE_API_URL), f"stamps/{stamp_id.lower()}")
    response = await client.get(url, timeout=10)
    if response.status_code in (400, 404):
        return None
    response.raise_for_status()
    stamp = response.json()
    percent = calculate_utilization_percent(
        coerce_int(stamp.get("utilization"), 0), stamp.get("depth"), stamp.get("bucketDepth"))
    status, warning = calculate_utilization_status(percent)
    return {
        **stamp,
        "local": True,
        "batchTTL": coerce_int(stamp.get("batchTTL"), 0),
        "utilizationPercent": percent,
        "utilizationStatus": status,
        "utilizationWarning": warning,
    }


async def validate_stamp_for_upload(stamp_id: str, local_only: bool = False) -> Dict[str, Any]:
    """
    Validates that a stamp is suitable for uploading data.

    Checks (in order):
    1. Stamp exists on the network
    2. Stamp is local (owned by connected node)
    3. Stamp is not expired (TTL > 0)
    4. Stamp is not at 100% utilization (full)
    5. Stamp is marked as usable (handles propagation delay)

    A full batch is reported as FULL, not NOT_USABLE, although the processed
    listing marks it usable=False (#819).

    Args:
        stamp_id: The batch ID of the stamp to validate

    Returns:
        Dict with stamp information including utilization status and any warnings

    Raises:
        StampValidationError: If stamp fails any blocking validation check
        httpx2.HTTPError: If unable to reach Swarm API
    """
    if local_only:
        # Just the one batch on the connected node. Used before settling a paid
        # upload, where the full network list would add a large, uncached fetch
        # to every paid request. A batch the node does not hold is reported as
        # not found, which is what the upload itself would run into.
        found_stamp = await _get_local_stamp_processed(stamp_id)
    else:
        # Get all processed stamps (includes utilization calculation)
        all_stamps = await get_all_stamps_processed()

        # Find the requested stamp (case-insensitive)
        found_stamp = None
        for stamp in all_stamps:
            if stamp.get("batchID") == stamp_id or stamp.get("batchID", "").lower() == stamp_id.lower():
                found_stamp = stamp
                break

    # Check 1: Stamp exists
    if not found_stamp:
        raise StampValidationError(
            message=f"Stamp '{stamp_id}' not found on the connected Swarm node.",
            status="not_found",
            code="NOT_FOUND",
            suggestion="Verify the stamp ID is correct. Use GET /api/v1/stamps/ to list available stamps."
        )

    utilization_percent = found_stamp.get("utilizationPercent")
    utilization_status = found_stamp.get("utilizationStatus")
    usable = found_stamp.get("usable")
    is_local = found_stamp.get("local", False)
    batch_ttl = found_stamp.get("batchTTL", 0)

    # Check 2: Stamp is local (owned by connected node)
    if not is_local:
        raise StampValidationError(
            message=(
                "This stamp exists on the network but is not owned by the connected Bee node. "
                "Only stamps purchased through or owned by this node can be used for uploads."
            ),
            status="not_local",
            code="NOT_LOCAL",
            suggestion=(
                "Use a stamp that was purchased through this node, or connect to the Bee node "
                "that owns this stamp. Use GET /api/v1/stamps/ to see stamps with 'local: true'."
            ),
            utilization_percent=utilization_percent,
            stamp_data=found_stamp
        )

    # Check 3: Stamp is not expired
    if batch_ttl <= TTL_THRESHOLD_EXPIRED:
        raise StampValidationError(
            message="Stamp has expired (TTL is 0 or negative). It can no longer be used for uploads.",
            status="expired",
            code="EXPIRED",
            suggestion="Purchase a new stamp with POST /api/v1/stamps/ or extend an existing one.",
            utilization_percent=utilization_percent,
            stamp_data=found_stamp
        )

    # Check 4: Stamp is not at 100% utilization
    if utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_FULL:
        raise StampValidationError(
            message=(
                "Stamp is completely full (100% utilized). "
                "No more data can be uploaded with this stamp."
            ),
            status="full",
            code="FULL",
            suggestion="Purchase a new stamp with POST /api/v1/stamps/ or use a different stamp.",
            utilization_percent=utilization_percent,
            stamp_data=found_stamp
        )

    # Check 5: Stamp is usable (handles propagation delay case). Reached only
    # when the batch is not full, so a False here is Bee's own verdict or one
    # of the other derived causes (expiring soon, invalid depth, unreadable),
    # which keep blocking as before.
    if usable is False:
        raise StampValidationError(
            message=(
                "Stamp is not yet usable for uploads. If this stamp was recently purchased, "
                "it may take 30-90 seconds for the network to propagate the stamp."
            ),
            status="not_usable",
            code="NOT_USABLE",
            suggestion=(
                "Wait 30-90 seconds after purchase and try again. "
                "Check stamp status with GET /api/v1/stamps/{stamp_id}/check to monitor when it becomes usable."
            ),
            utilization_percent=utilization_percent,
            stamp_data=found_stamp
        )

    # Build warnings (non-blocking issues)
    warnings = []

    # Warning: Low TTL
    if batch_ttl > 0 and batch_ttl < TTL_THRESHOLD_LOW:
        hours_remaining = batch_ttl / 3600
        warnings.append({
            "code": "LOW_TTL",
            "message": f"Stamp expires in less than 1 hour ({hours_remaining:.1f} hours remaining).",
            "suggestion": "Consider extending the stamp or purchasing a new one soon."
        })

    # Warning: Nearly full (95%+)
    if utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_CRITICAL:
        warnings.append({
            "code": "NEARLY_FULL",
            "message": f"Stamp is {utilization_percent}% utilized and nearly full.",
            "suggestion": "Uploads may fail for large files. Consider purchasing a new stamp."
        })
    # Warning: Approaching full (80%+)
    elif utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_WARNING:
        warnings.append({
            "code": "HIGH_UTILIZATION",
            "message": f"Stamp is {utilization_percent}% utilized.",
            "suggestion": "Monitor usage and consider purchasing additional stamps."
        })

    return {
        "batchID": found_stamp.get("batchID"),
        "utilizationPercent": utilization_percent,
        "utilizationStatus": utilization_status,
        "utilizationWarning": found_stamp.get("utilizationWarning"),
        "usable": usable,
        "local": is_local,
        "batchTTL": batch_ttl,
        "expectedExpiration": found_stamp.get("expectedExpiration"),
        "warnings": warnings
    }


async def check_upload_failure_reason(stamp_id: str, error_message: str) -> Optional[Dict[str, Any]]:
    """
    Checks if an upload failure was due to stamp issues and provides structured diagnostics.

    This is called after Bee rejects an upload to provide a more helpful error message.
    It checks for common stamp-related failure reasons in priority order.

    Args:
        stamp_id: The batch ID of the stamp that was used
        error_message: The error message from the failed upload

    Returns:
        Dict with structured error info if stamp issue was the cause:
        {
            "code": str,          # Error code (e.g., "FULL", "NOT_LOCAL")
            "message": str,       # Human-readable error message
            "suggestion": str,    # Actionable suggestion
            "stamp_status": dict  # Stamp status info if available
        }
        Returns None if unable to determine the cause.
    """
    try:
        # Get stamp information
        all_stamps = await get_all_stamps_processed()
        found_stamp = None
        for stamp in all_stamps:
            if stamp.get("batchID") == stamp_id or stamp.get("batchID", "").lower() == stamp_id.lower():
                found_stamp = stamp
                break

        # Stamp not found - possibly wrong node or deleted
        if not found_stamp:
            return {
                "code": "NOT_FOUND",
                "message": f"Stamp '{stamp_id[:16]}...' was not found on the connected Swarm node.",
                "suggestion": "Verify the stamp ID is correct and that you're connected to the right Bee node.",
                "stamp_status": None
            }

        utilization_percent = found_stamp.get("utilizationPercent")
        utilization_status = found_stamp.get("utilizationStatus")
        is_local = found_stamp.get("local", False)
        usable = found_stamp.get("usable")
        batch_ttl = found_stamp.get("batchTTL", 0)

        stamp_status = {
            "exists": True,
            "local": is_local,
            "usable": usable,
            "utilizationPercent": utilization_percent,
            "utilizationStatus": utilization_status,
            "batchTTL": batch_ttl,
            "expectedExpiration": found_stamp.get("expectedExpiration")
        }

        # Check issues in priority order (most specific first)

        # 1. Stamp is not local
        if not is_local:
            return {
                "code": "NOT_LOCAL",
                "message": (
                    f"Upload failed because stamp '{stamp_id[:16]}...' is not owned by this Bee node. "
                    "Only stamps purchased through this node can be used for uploads."
                ),
                "suggestion": (
                    "Use a stamp with 'local: true' from GET /api/v1/stamps/, "
                    "or connect to the Bee node that owns this stamp."
                ),
                "stamp_status": stamp_status
            }

        # 2. Stamp is expired
        if batch_ttl <= 0:
            return {
                "code": "EXPIRED",
                "message": f"Upload failed because stamp '{stamp_id[:16]}...' has expired.",
                "suggestion": "Purchase a new stamp with POST /api/v1/stamps/ or extend an existing one.",
                "stamp_status": stamp_status
            }

        # 3. Stamp is full. Checked before NOT_USABLE: the processed listing
        # marks a full batch usable=False although Bee says usable:true (#819).
        if utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_FULL:
            return {
                "code": "FULL",
                "message": (
                    f"Upload failed because stamp '{stamp_id[:16]}...' is completely full (100% utilized). "
                    "No more data can be uploaded with this stamp."
                ),
                "suggestion": "Purchase a new stamp with POST /api/v1/stamps/ or use a different stamp.",
                "stamp_status": stamp_status
            }

        # 4. Bee has not activated the batch yet. Only Bee's own usable:false
        # counts: a full batch is usable at Bee and handled above, and the
        # other derived causes (expiring soon, invalid depth, unreadable) have
        # no code that would describe them better than the plain 502 (#819).
        if bee_reports_not_usable(found_stamp):
            return {
                "code": "NOT_USABLE",
                "message": (
                    f"Upload failed because stamp '{stamp_id[:16]}...' is not yet usable. "
                    "If recently purchased, it may take 30-90 seconds to propagate."
                ),
                "suggestion": (
                    "Wait 30-90 seconds and try again. "
                    "Check stamp status with GET /api/v1/stamps/{stamp_id}/check."
                ),
                "stamp_status": stamp_status
            }

        # 5. Stamp is nearly full (may have caused failure for large files)
        if utilization_status == "critical":
            return {
                "code": "NEARLY_FULL",
                "message": (
                    f"Upload may have failed because stamp '{stamp_id[:16]}...' is nearly full "
                    f"({utilization_percent}% utilized). Large files may not fit."
                ),
                "suggestion": "Try with a smaller file, or purchase a new stamp with more capacity.",
                "stamp_status": stamp_status,
                "original_error": error_message
            }

        # Could not determine specific cause
        return None

    except Exception as e:
        logger.warning(f"Error checking upload failure reason: {exc_text(e)}")
        return None


async def get_stamp_health_check(stamp_id: str) -> Dict[str, Any]:
    """
    Performs a comprehensive health check on a stamp for the /check endpoint.

    Returns all errors and warnings without throwing exceptions.

    Args:
        stamp_id: The batch ID of the stamp to check

    Returns:
        Dict with:
        {
            "stamp_id": str,
            "can_upload": bool,
            "errors": List[Dict],   # Blocking issues
            "warnings": List[Dict], # Non-blocking issues
            "status": Dict          # Current stamp status
        }
    """
    errors = []
    warnings = []

    # Get all processed stamps
    try:
        all_stamps = await get_all_stamps_processed()
    except Exception as e:
        logger.error(f"Failed to fetch stamps for health check: {exc_text(e)}")
        return {
            "stamp_id": stamp_id,
            "can_upload": False,
            "errors": [{
                "code": "API_ERROR",
                "message": "Failed to fetch stamp data from Bee node.",
                "suggestion": "Check that the Bee node is running and accessible."
            }],
            "warnings": [],
            "status": {
                "exists": False,
                "local": False,
                "usable": None,
                "utilizationPercent": None,
                "utilizationStatus": None,
                "batchTTL": None,
                "expectedExpiration": None,
                "secondsSincePurchase": None,
                "estimatedReadyAt": None,
                "propagationStatus": None
            }
        }

    # Find the requested stamp
    found_stamp = None
    for stamp in all_stamps:
        if stamp.get("batchID") == stamp_id or stamp.get("batchID", "").lower() == stamp_id.lower():
            found_stamp = stamp
            break

    # Check: Stamp exists
    if not found_stamp:
        return {
            "stamp_id": stamp_id,
            "can_upload": False,
            "errors": [{
                "code": "NOT_FOUND",
                "message": f"Stamp '{stamp_id}' not found on the connected Swarm node.",
                "suggestion": "Verify the stamp ID is correct. Use GET /api/v1/stamps/ to list available stamps."
            }],
            "warnings": [],
            "status": {
                "exists": False,
                "local": False,
                "usable": None,
                "utilizationPercent": None,
                "utilizationStatus": None,
                "batchTTL": None,
                "expectedExpiration": None,
                "secondsSincePurchase": None,
                "estimatedReadyAt": None,
                "propagationStatus": None
            }
        }

    # Extract stamp properties
    utilization_percent = found_stamp.get("utilizationPercent")
    utilization_status = found_stamp.get("utilizationStatus")
    usable = found_stamp.get("usable")
    is_local = found_stamp.get("local", False)
    batch_ttl = found_stamp.get("batchTTL", 0)
    expected_expiration = found_stamp.get("expectedExpiration")

    status = {
        "exists": True,
        "local": is_local,
        "usable": usable,
        "utilizationPercent": utilization_percent,
        "utilizationStatus": utilization_status,
        "batchTTL": batch_ttl,
        "expectedExpiration": expected_expiration,
        "secondsSincePurchase": found_stamp.get("secondsSincePurchase"),
        "estimatedReadyAt": found_stamp.get("estimatedReadyAt"),
        "propagationStatus": found_stamp.get("propagationStatus")
    }

    # Check for errors (blocking issues)

    # Error: Not local
    if not is_local:
        errors.append({
            "code": "NOT_LOCAL",
            "message": "This stamp is not owned by the connected Bee node.",
            "suggestion": (
                "Use a stamp that was purchased through this node, or connect to the Bee node "
                "that owns this stamp. Use GET /api/v1/stamps/ to see stamps with 'local: true'."
            )
        })

    # Error: Expired
    if batch_ttl <= TTL_THRESHOLD_EXPIRED:
        errors.append({
            "code": "EXPIRED",
            "message": "Stamp has expired (TTL is 0 or negative).",
            "suggestion": "Purchase a new stamp with POST /api/v1/stamps/ or extend an existing one."
        })

    # Error: Not usable. Not for a full batch: the processed listing marks it
    # usable=False although Bee says usable:true, and FULL below reports it
    # (#819). The other derived causes keep reporting NOT_USABLE as before.
    full = utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_FULL
    if usable is False and batch_ttl > 0 and not full:  # Only if not already expired
        errors.append({
            "code": "NOT_USABLE",
            "message": (
                "Stamp is not yet usable. If recently purchased, it may take 30-90 seconds "
                "for the network to propagate the stamp."
            ),
            "suggestion": "Wait 30-90 seconds after purchase and check again."
        })

    # Error: Full
    if full:
        errors.append({
            "code": "FULL",
            "message": "Stamp is completely full (100% utilized).",
            "suggestion": "Purchase a new stamp with POST /api/v1/stamps/ or use a different stamp."
        })

    # Check for warnings (non-blocking issues)

    # Warning: Low TTL
    if batch_ttl > 0 and batch_ttl < TTL_THRESHOLD_LOW:
        hours_remaining = batch_ttl / 3600
        warnings.append({
            "code": "LOW_TTL",
            "message": f"Stamp expires in less than 1 hour ({hours_remaining:.1f} hours remaining).",
            "suggestion": "Consider extending the stamp or purchasing a new one soon."
        })

    # Warning: Nearly full (95%+)
    if utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_CRITICAL and utilization_percent < UTILIZATION_THRESHOLD_FULL:
        warnings.append({
            "code": "NEARLY_FULL",
            "message": f"Stamp is {utilization_percent}% utilized and nearly full.",
            "suggestion": "Uploads may fail for large files. Consider purchasing a new stamp."
        })
    # Warning: High utilization (80%+)
    elif utilization_percent is not None and utilization_percent >= UTILIZATION_THRESHOLD_WARNING:
        warnings.append({
            "code": "HIGH_UTILIZATION",
            "message": f"Stamp is {utilization_percent}% utilized.",
            "suggestion": "Monitor usage and consider purchasing additional stamps."
        })

    return {
        "stamp_id": found_stamp.get("batchID"),
        "can_upload": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "status": status
    }
