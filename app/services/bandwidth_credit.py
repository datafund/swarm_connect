# app/services/bandwidth_credit.py
"""
Bandwidth Credit Ledger for prepaid, byte-denominated upload credit.

The chunk-forwarding feature (Flow A) bills bandwidth, not storage. Because x402
is per-request, pricing each tiny chunk individually would collapse onto the
minimum-price floor every time. Instead a client makes ONE x402 payment to top up
a byte-denominated credit balance keyed to its address; each chunk upload debits
bytes from that balance.

This module is the accounting primitive only — pricing, the top-up endpoint, and
debit-on-upload wiring live in the x402/endpoint layers (see issue #221).

State is persisted to a JSON file (atomic writes) for durability across restarts.
Modeled on app/services/stamp_ownership.py.
"""
import json
import logging
import secrets
from datetime import datetime, timezone
from threading import Lock
from typing import Dict, Optional, Tuple

from app.core.atomic_io import atomic_write_json, load_json_state, unreadable_state
from app.core.config import settings

logger = logging.getLogger(__name__)


BYTES_PER_MB = 1_000_000  # 1 MB = 10^6 bytes, matching the API documentation

# Header a client presents its credit token in. Here so the endpoint and the
# rate limiter, which exempts credit-funded uploads (#696), read the same one.
CREDIT_TOKEN_HEADER = "X-Bandwidth-Credit-Token"


def parse_topup_mb(raw) -> Optional[int]:
    """Parse the `mb` top-up parameter, strictly and in exactly one way.

    Returns None when the value is not a plain integer.

    This exists because the value was previously parsed twice with different
    rules: the x402 pricing dependency used int(), which raises on a
    float-formatted string like "1000000.0", while the endpoint used Pydantic's
    lax int coercion, which accepts it. Pricing therefore fell back to the
    minimum while the handler credited the full amount — a client could pay for
    100 MB and receive a terabyte. Both paths must derive their number from this
    one function so they cannot disagree.
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def valid_topup_mb(raw) -> Optional[int]:
    """The top-up amount POST /chunks/credit accepts, or None when it refuses it
    with 422: not a plain integer (parse_topup_mb), or below 1.

    The endpoint and the x402 dependency both apply this one rule, so a value the
    endpoint would refuse is refused before payment too (#427).
    """
    mb = parse_topup_mb(raw)
    return mb if mb is not None and mb >= 1 else None


def invalid_topup_mb_detail(raw) -> str:
    """The 422 detail for an amount valid_topup_mb refuses."""
    return f"'mb' must be a whole number of megabytes, got {raw!r}"


def effective_topup_mb(mb: int) -> int:
    """Apply the configured minimum top-up.

    Pricing and crediting must apply this identically, or the caller is charged
    for one amount and credited another.
    """
    minimum = settings.BANDWIDTH_CREDIT_MIN_TOPUP_MB
    return mb if mb >= minimum else minimum


class BandwidthCreditManager:
    """
    Tracks prepaid bandwidth credit balances (in bytes) per client address.

    Thread-safe: all balance mutations happen under a single lock so that a
    check-and-debit is atomic and concurrent debits can never drive a balance
    negative or double-spend.
    """

    def __init__(self, state_file: Optional[str] = None):
        # address -> {balance_bytes, updated_at, total_topped_up_bytes, token}
        self._balances: Dict[str, dict] = {}
        # token -> address (rebuilt from balances on load; the token also lives
        # inside each balance entry so the existing persistence format is unchanged)
        self._token_index: Dict[str, str] = {}
        self._lock = Lock()
        self._state_file = state_file
        # Every write saves the whole ledger, so none may happen before the
        # file has been read: see _ensure_loaded.
        self._loaded = False

    def _get_state_file_path(self) -> str:
        """Get the state file path, using override or settings."""
        return self._state_file or settings.BANDWIDTH_CREDIT_STATE_FILE

    @staticmethod
    def _normalize(address: str) -> str:
        """Normalize an address for use as a ledger key (lowercase)."""
        return address.lower() if address else address

    def _save_state(self):
        """Persist the ledger to the state file."""
        state_file = self._get_state_file_path()
        try:
            atomic_write_json(state_file, self._balances)
            logger.debug(f"Saved bandwidth credit ledger: {len(self._balances)} accounts to {state_file}")
        except Exception as e:
            logger.error(f"Failed to save bandwidth credit ledger to {state_file}: {e}")

    def _load_state(self):
        """Load the ledger from the state file.

        A missing file starts an empty ledger. An unreadable one raises
        StateLoadError (see load_json_state): these are prepaid balances, and
        starting empty would let the next credit or debit overwrite them.
        """
        state_file = self._get_state_file_path()
        data = load_json_state(state_file)
        if data is None:
            logger.info(f"No bandwidth credit ledger at {state_file}, starting fresh")
            self._balances = {}
        else:
            for address, entry in data.items():
                if not isinstance(entry, dict) or not isinstance(entry.get("balance_bytes", 0), int):
                    raise unreadable_state(state_file, f"entry {address[:12]} has no valid balance")
            self._balances = data
            logger.info(f"Loaded bandwidth credit ledger: {len(self._balances)} accounts from {state_file}")

        # Rebuild the token index from the loaded balances
        self._token_index = {
            entry["token"]: addr
            for addr, entry in self._balances.items()
            if entry.get("token")
        }
        self._loaded = True

    def _ensure_loaded(self):
        """Read the file before the first write; call with self._lock held.

        Raises StateLoadError for an unreadable file, so the write is refused.
        """
        if not self._loaded:
            self._load_state()

    def credit(self, address: str, bytes_amount: int) -> int:
        """
        Add prepaid credit to an address's balance.

        Args:
            address: Client address (e.g. the x402 payer / owner).
            bytes_amount: Positive number of bytes to add.

        Returns:
            The new balance in bytes.

        Raises:
            ValueError: If bytes_amount is not positive or address is empty.
        """
        if not address:
            raise ValueError("address is required")
        if bytes_amount <= 0:
            raise ValueError(f"credit amount must be positive, got {bytes_amount}")

        key = self._normalize(address)
        with self._lock:
            self._ensure_loaded()
            entry = self._balances.get(key) or {
                "balance_bytes": 0,
                "total_topped_up_bytes": 0,
                "updated_at": None,
            }
            entry["balance_bytes"] = int(entry.get("balance_bytes", 0)) + int(bytes_amount)
            entry["total_topped_up_bytes"] = int(entry.get("total_topped_up_bytes", 0)) + int(bytes_amount)
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._balances[key] = entry
            new_balance = entry["balance_bytes"]
            logger.info(f"Credited {bytes_amount} bytes to {key[:10]}..., new balance {new_balance} bytes")
            self._save_state()
            return new_balance

    def debit(self, address: str, bytes_amount: int) -> Tuple[bool, int]:
        """
        Atomically debit bytes from an address's balance if sufficient.

        Args:
            address: Client address.
            bytes_amount: Positive number of bytes to debit.

        Returns:
            Tuple of (success, remaining_balance). On insufficient credit,
            returns (False, current_balance) and the balance is left unchanged.

        Raises:
            ValueError: If bytes_amount is not positive or address is empty.
        """
        if not address:
            raise ValueError("address is required")
        if bytes_amount <= 0:
            raise ValueError(f"debit amount must be positive, got {bytes_amount}")

        key = self._normalize(address)
        with self._lock:
            self._ensure_loaded()
            entry = self._balances.get(key)
            current = int(entry.get("balance_bytes", 0)) if entry else 0
            if current < bytes_amount:
                return False, current
            entry["balance_bytes"] = current - int(bytes_amount)
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            remaining = entry["balance_bytes"]
            self._save_state()
            return True, remaining

    def balance(self, address: str) -> int:
        """Return the current balance in bytes for an address (0 if unknown)."""
        if not address:
            return 0
        key = self._normalize(address)
        with self._lock:
            entry = self._balances.get(key)
            return int(entry.get("balance_bytes", 0)) if entry else 0

    def get_info(self, address: str) -> Optional[dict]:
        """Return the full ledger entry for an address (for status endpoints)."""
        if not address:
            return None
        key = self._normalize(address)
        with self._lock:
            entry = self._balances.get(key)
            return dict(entry) if entry else None

    def account_count(self) -> int:
        """Number of accounts with a non-zero balance (for metrics)."""
        with self._lock:
            return sum(1 for e in self._balances.values() if int(e.get("balance_bytes", 0)) > 0)

    def total_outstanding_bytes(self) -> int:
        """Sum of all unspent credit balances in bytes (for metrics)."""
        with self._lock:
            return sum(int(e.get("balance_bytes", 0)) for e in self._balances.values())

    def issue_token(self, address: str, rotate: bool = False) -> str:
        """
        Return a bearer credit token bound to an address, creating one if needed.

        The token is the credit account's API key: it is established at x402 top-up
        time (the address is the verified x402 payer) and presented on subsequent
        chunk uploads to spend the prepaid balance. Idempotent — repeated calls for
        the same address return the same token — unless `rotate` is set, which
        replaces it and revokes the old one. A rotation is saved before it is
        returned; if the save fails it is undone and the error propagates.

        Args:
            address: Client address (the x402 payer that funded the credit).

        Returns:
            The bearer token string.

        Raises:
            ValueError: If address is empty.
        """
        if not address:
            raise ValueError("address is required")
        key = self._normalize(address)
        with self._lock:
            self._ensure_loaded()
            entry = self._balances.get(key)
            if entry is None:
                entry = {
                    "balance_bytes": 0,
                    "total_topped_up_bytes": 0,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                self._balances[key] = entry
            existing = entry.get("token")
            if existing and not rotate:
                return existing
            if existing:
                # Rotation revokes the old token at once (#380): the point is
                # to cut off whoever else may hold it.
                self._token_index.pop(existing, None)
            token = secrets.token_urlsafe(32)
            previous_updated = entry.get("updated_at")
            entry["token"] = token
            entry["updated_at"] = datetime.now(timezone.utc).isoformat()
            self._token_index[token] = key
            if not rotate:
                self._save_state()
                return token
            # A rotation that is not on disk is undone by the next restart,
            # which would bring the possibly leaked token back and invalidate
            # the one just handed out. Only report success once it is saved.
            try:
                atomic_write_json(self._get_state_file_path(), self._balances)
            except Exception:
                self._token_index.pop(token, None)
                entry["token"] = existing
                entry["updated_at"] = previous_updated
                if existing:
                    self._token_index[existing] = key
                elif not entry.get("token"):
                    entry.pop("token", None)
                raise
            return token

    def resolve_token(self, token: str) -> Optional[str]:
        """Resolve a bearer credit token to its address, or None if unknown."""
        if not token:
            return None
        with self._lock:
            return self._token_index.get(token)

    def load_on_startup(self):
        """Load ledger state on application startup."""
        self._load_state()


# Global singleton instance
bandwidth_credit_manager = BandwidthCreditManager()
