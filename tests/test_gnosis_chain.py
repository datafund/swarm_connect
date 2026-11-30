# tests/test_gnosis_chain.py
"""
Tests for the Gnosis chain client (Flow B #227).

The on-chain orchestration is tested by patching _connect() to return a fake
web3 + account, so no RPC or web3 internals are needed.
"""
import asyncio
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address

from web3.exceptions import TimeExhausted

from app.services import gnosis_chain
from app.services.gnosis_chain import (
    APPROVE_BUFFER_BATCHES,
    CHAIN_DEFAULTS,
    CREATE_BATCH_GAS_MARGIN,
    RECEIPT_TIMEOUT_SECONDS,
    GnosisChainClient,
    GnosisChainError,
    SignerBusy,
    TransactionPending,
    compute_batch_id,
)
from app.services.swarm_api import PLUR_PER_BZZ

KEY = "0x" + "11" * 32
ADDR = Account.from_key(KEY).address
OWNER = Account.from_key("0x" + "22" * 32).address
NONCE = b"\x33" * 32


# --------------------------------------------------------------------------- #
# pure helpers / config
# --------------------------------------------------------------------------- #
def test_compute_batch_id_matches_abi_encode():
    expected = "0x" + keccak(abi_encode(["address", "bytes32"], [ADDR, NONCE])).hex()
    assert compute_batch_id(ADDR, NONCE) == expected
    assert len(compute_batch_id(ADDR, NONCE)) == 66


def test_chain_defaults_select_addresses_by_chain_id():
    mainnet = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    assert mainnet._postage.lower() == CHAIN_DEFAULTS[100]["postage_stamp"].lower()
    assert mainnet._bzz.lower() == CHAIN_DEFAULTS[100]["bzz_token"].lower()
    testnet = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=11155111)
    assert testnet._postage.lower() == CHAIN_DEFAULTS[11155111]["postage_stamp"].lower()


def test_explicit_addresses_override_defaults():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100,
                          postage_stamp="0x" + "ab" * 20, bzz_token="0x" + "cd" * 20)
    assert c._postage == "0x" + "ab" * 20


def test_is_configured():
    assert GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100).is_configured is True
    assert GnosisChainClient(rpc_url=None, private_key=None, chain_id=100).is_configured is False


def test_repr_never_leaks_key():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    assert KEY not in repr(c)
    assert "11" * 32 not in repr(c)


# --------------------------------------------------------------------------- #
# create_batch orchestration (fake web3 via patched _connect)
# --------------------------------------------------------------------------- #
def _fakes(allowance: int, receipt_status: int = 1):
    acct = MagicMock()
    acct.address = ADDR
    acct.sign_transaction.return_value = MagicMock(raw_transaction=b"raw")

    contract = MagicMock()
    contract.functions.allowance.return_value.call.return_value = allowance
    contract.functions.balanceOf.return_value.call.return_value = 10**18
    contract.functions.approve.return_value.build_transaction.return_value = {"from": ADDR}
    contract.functions.createBatch.return_value.build_transaction.return_value = {"from": ADDR}

    receipt = MagicMock()
    receipt.status = receipt_status
    receipt.transactionHash.hex.return_value = "0xdeadbeef"

    w3 = MagicMock()
    w3.is_connected.return_value = True
    w3.eth.contract.return_value = contract
    w3.eth.get_transaction_count.return_value = 0
    w3.eth.gas_price = 1_000_000_000
    w3.eth.estimate_gas.return_value = 200_000
    w3.eth.send_raw_transaction.return_value = b"txh"
    w3.eth.wait_for_transaction_receipt.return_value = receipt
    return w3, acct, contract


def test_create_batch_approves_when_allowance_insufficient():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, contract = _fakes(allowance=0)  # below total cost -> approve needed
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
        res = c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    assert res["batch_id"] == compute_batch_id(ADDR, NONCE)
    assert res["tx_hash"] == "0xdeadbeef"
    assert res["owner"] == to_checksum_address(OWNER)
    contract.functions.approve.assert_called_once()
    contract.functions.createBatch.assert_called_once()


def test_create_batch_skips_approve_when_allowance_sufficient():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, contract = _fakes(allowance=10**30)  # standing allowance well above the buffer
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
        c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    contract.functions.approve.assert_not_called()
    contract.functions.createBatch.assert_called_once()


def test_create_batch_raises_on_revert():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, _ = _fakes(allowance=10**30, receipt_status=0)  # reverted createBatch
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
        with pytest.raises(GnosisChainError):
            c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)


@pytest.mark.asyncio
async def test_create_batch_async_wraps_sync():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, _ = _fakes(allowance=0)
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
        res = await c.create_batch(OWNER, 1000, 17, nonce=NONCE)
    assert res["batch_id"] == compute_batch_id(ADDR, NONCE)


# --------------------------------------------------------------------------- #
# signer preflight (#231)
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_preflight_ok_when_funded():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    c.get_balances = AsyncMock(return_value={
        "xbzz_plur": 10 * 10**16, "xdai_wei": 10**18, "address": ADDR})  # 10 BZZ, 1 xDAI
    pf = await c.preflight(required_plur=2 * 10**16)
    assert pf["ok"] and not pf["is_critical"]
    assert pf["warnings"] == []


@pytest.mark.asyncio
async def test_preflight_critical_no_gas():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    c.get_balances = AsyncMock(return_value={
        "xbzz_plur": 10 * 10**16, "xdai_wei": 0, "address": ADDR})  # no xDAI -> no gas
    pf = await c.preflight(required_plur=10**16)
    assert pf["is_critical"] and not pf["ok"]
    assert any("xDAI" in w for w in pf["warnings"])


@pytest.mark.asyncio
async def test_preflight_critical_insufficient_bzz():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    c.get_balances = AsyncMock(return_value={
        "xbzz_plur": 10**15, "xdai_wei": 10**18, "address": ADDR})  # 0.1 BZZ < cost
    pf = await c.preflight(required_plur=10**16)  # needs 1 BZZ
    assert pf["is_critical"]
    assert any("xBZZ" in w for w in pf["warnings"])


# --------------------------------------------------------------------------- #
# signer serialisation, standing allowance, receipt timeout (#368)
# --------------------------------------------------------------------------- #
def _buffer_target():
    from app.core.config import settings
    return int(settings.STAMP_FOR_OTHERS_MAX_BZZ * PLUR_PER_BZZ) * APPROVE_BUFFER_BATCHES


def test_approve_sets_a_buffered_allowance_not_the_exact_cost():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, contract = _fakes(allowance=0)
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
        c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    approved = contract.functions.approve.call_args.args[1]
    assert approved == _buffer_target()
    assert approved > 1000 * 2 ** 17


def test_allowance_topped_up_before_it_runs_low():
    """Enough for this batch is not enough: a timed-out batch may still draw on it."""
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, contract = _fakes(allowance=_buffer_target() // 2 - 1)
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
        c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    contract.functions.approve.assert_called_once()


class _Chain:
    """Fake web3 that hands out the `pending` nonce like a node and records order.

    Steps are tagged with the worker thread, which is one per request here.
    """

    def __init__(self, allowance=0):
        self.sent = []          # nonces of broadcast transactions, in order
        self.mined = 0          # how many of them are confirmed ("latest" nonce)
        self.events = []        # (request tag, step)
        self.lock = threading.Lock()
        self.allowance = allowance
        self.timeout_create = False
        self.local = threading.local()  # kind of the last transaction this thread sent

        self.acct = MagicMock()
        self.acct.address = ADDR
        self.acct.sign_transaction.side_effect = lambda tx: MagicMock(raw_transaction=tx)

        contract = MagicMock()
        contract.functions.allowance.return_value.call.side_effect = lambda: self.allowance
        contract.functions.approve.side_effect = lambda spender, amount: self._fn("approve")
        contract.functions.createBatch.side_effect = lambda *a: self._fn("createBatch")
        self.contract = contract

        w3 = MagicMock()
        w3.is_connected.return_value = True
        w3.eth.contract.return_value = contract
        w3.eth.get_transaction_count.side_effect = lambda addr, block: self._nonce(block)
        w3.eth.send_raw_transaction.side_effect = self._send
        w3.eth.wait_for_transaction_receipt.side_effect = self._receipt
        self.w3 = w3

    def _fn(self, kind):
        fn = MagicMock()
        fn.build_transaction.side_effect = lambda params: {"kind": kind, **params}
        return fn

    def _nonce(self, block):
        with self.lock:
            n = len(self.sent) if block == "pending" else self.mined
        time.sleep(0.02)  # widen the read-then-send window a race would need
        return n

    def _send(self, tx):
        with self.lock:
            self.sent.append(tx["nonce"])
            self.events.append((threading.get_ident(), tx["kind"]))
            if tx["kind"] == "approve":
                self.allowance = 10**30
        self.local.kind = tx["kind"]
        return b"\x12" * 32

    def _receipt(self, txh, timeout):
        time.sleep(0.02)
        if self.timeout_create and self.local.kind == "createBatch":
            raise TimeExhausted("not in chain")
        with self.lock:
            self.mined += 1
        r = MagicMock()
        r.status = 1
        r.transactionHash.hex.return_value = "0x" + "12" * 32
        return r


@pytest.mark.asyncio
async def test_concurrent_create_batch_is_serialised():
    """Two requests at once: distinct nonces, and no interleaving of their steps.

    Without the lock both read nonce 0 (one transaction replaces the other), and
    request B's approve can land between A's approve and A's createBatch.
    """
    chain = _Chain(allowance=0)
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    with patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct)):
        await asyncio.gather(*[
            c.create_batch(OWNER, 1000, 17, nonce=bytes([i]) * 32) for i in range(3)
        ])

    assert sorted(chain.sent) == list(range(len(chain.sent))), f"nonce reused: {chain.sent}"
    tags = [t for t, _ in chain.events]
    # Each request's transactions are contiguous: A A B C, never A B A.
    runs = [t for i, t in enumerate(tags) if i == 0 or tags[i - 1] != t]
    assert len(runs) == len(set(runs)) == 3, chain.events
    # One approve for the lot: the buffered allowance covers the later requests.
    assert [k for _, k in chain.events].count("approve") == 1


def test_receipt_timeout_on_create_batch_reports_pending_with_tx_hash():
    chain = _Chain(allowance=10**30)
    chain.timeout_create = True
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    with patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct)):
        with pytest.raises(TransactionPending) as ei:
            c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
        # Not a GnosisChainError: that would mean "not created", and it may be.
        assert not isinstance(ei.value, GnosisChainError)
        assert ei.value.tx_hash == "0x" + "12" * 32
        assert ei.value.batch_id == compute_batch_id(ADDR, NONCE)


def test_request_after_a_stuck_transaction_is_refused_and_sends_nothing():
    """Otherwise it queues behind the stuck one, times out too, and is charged a 202."""
    chain = _Chain(allowance=10**30)
    chain.timeout_create = True
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    with patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct)):
        with pytest.raises(TransactionPending):
            c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
        sent = len(chain.sent)
        chain.timeout_create = False
        with pytest.raises(SignerBusy, match="unconfirmed"):
            c._create_batch_sync(OWNER, 1000, 17, 16, False, b"\x44" * 32)
        assert len(chain.sent) == sent
        # Once the stuck transaction confirms, the signer is usable again.
        chain.mined = len(chain.sent)
        c._create_batch_sync(OWNER, 1000, 17, 16, False, b"\x55" * 32)
        assert len(chain.sent) == sent + 1


def test_signer_lock_wait_is_bounded():
    chain = _Chain(allowance=10**30)
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    c._signer_lock.acquire()  # another request holds the signer
    try:
        with patch.object(gnosis_chain, "SIGNER_LOCK_TIMEOUT_SECONDS", 0.05), \
             patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct)):
            with pytest.raises(SignerBusy, match="busy"):
                c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    finally:
        c._signer_lock.release()
    assert chain.sent == []


# --------------------------------------------------------------------------- #
# check_signer_available: the read-only check before a payment settles (#692)
# --------------------------------------------------------------------------- #
def test_signer_check_refuses_a_held_lock_without_any_rpc_call():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    c._signer_lock.acquire()  # another request is creating a batch
    try:
        with patch.object(GnosisChainClient, "_connect") as connect:
            with pytest.raises(SignerBusy, match="busy"):
                asyncio.run(c.check_signer_available())
        connect.assert_not_called()
    finally:
        c._signer_lock.release()


def test_signer_check_refuses_an_unconfirmed_transaction_and_sends_nothing():
    chain = _Chain(allowance=10**30)
    chain.sent = [0]  # one transaction sent, none mined: pending 1 > latest 0
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    with patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct)):
        with pytest.raises(SignerBusy, match="unconfirmed"):
            asyncio.run(c.check_signer_available())
    assert chain.sent == [0]
    assert not c._signer_lock.locked()  # the check takes no lock


def test_signer_check_passes_an_idle_signer():
    chain = _Chain(allowance=10**30)
    chain.sent, chain.mined = [0, 1], 2
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    with patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct)):
        asyncio.run(c.check_signer_available())
    assert chain.sent == [0, 1]


def test_signer_check_reports_an_unreadable_state():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    with patch.object(GnosisChainClient, "_connect", side_effect=GnosisChainError("cannot connect")):
        with pytest.raises(gnosis_chain.SignerStateUnavailable):
            asyncio.run(c.check_signer_available())
    chain = _Chain()
    chain.w3.eth.get_transaction_count.side_effect = OSError("rpc down")
    with patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct)):
        with pytest.raises(gnosis_chain.SignerStateUnavailable):
            asyncio.run(c.check_signer_available())


def test_signer_check_is_bounded_in_time():
    chain = _Chain()
    chain.w3.eth.get_transaction_count.side_effect = lambda addr, block: time.sleep(0.5) or 0
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    with patch.object(gnosis_chain, "SIGNER_CHECK_TIMEOUT_SECONDS", 0.05), \
         patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct)):
        async def timed():
            start = time.monotonic()
            with pytest.raises(gnosis_chain.SignerStateUnavailable, match="not read within"):
                await c.check_signer_available()
            return time.monotonic() - start
        # Measured inside the loop: asyncio.run itself then waits for the
        # worker thread to finish its read before it returns.
        assert asyncio.run(timed()) < 0.4


def test_receipt_waits_share_one_budget():
    """approve + createBatch together wait at most RECEIPT_TIMEOUT_SECONDS."""
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, contract = _fakes(allowance=0)
    clock = [1000.0]
    receipt = w3.eth.wait_for_transaction_receipt.return_value

    def slow_receipt(txh, timeout):
        clock[0] += 50  # each confirmation takes 50 s
        return receipt

    w3.eth.wait_for_transaction_receipt.side_effect = slow_receipt
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)), \
         patch.object(gnosis_chain.time, "monotonic", lambda: clock[0]):
        c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    waits = [call.kwargs["timeout"] for call in w3.eth.wait_for_transaction_receipt.call_args_list]
    assert waits == [RECEIPT_TIMEOUT_SECONDS, RECEIPT_TIMEOUT_SECONDS - 50]


def test_create_batch_not_sent_when_approve_used_up_the_budget():
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, contract = _fakes(allowance=0)
    clock = [1000.0]
    receipt = w3.eth.wait_for_transaction_receipt.return_value

    def slow_receipt(txh, timeout):
        clock[0] += RECEIPT_TIMEOUT_SECONDS - 5
        return receipt

    w3.eth.wait_for_transaction_receipt.side_effect = slow_receipt
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)), \
         patch.object(gnosis_chain.time, "monotonic", lambda: clock[0]):
        with pytest.raises(GnosisChainError, match="createBatch not sent"):
            c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    contract.functions.createBatch.assert_not_called()


def test_create_batch_gas_has_a_floor_and_a_margin():
    from app.services.gnosis_chain import CREATE_BATCH_GAS_CAP, CREATE_BATCH_GAS_FLOOR
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    for estimate, expected in (
        (200_000, CREATE_BATCH_GAS_FLOOR),                        # low estimate: the floor
        (1_000_000, int(1_000_000 * CREATE_BATCH_GAS_MARGIN)),    # high estimate: the margin
        (2_900_000, CREATE_BATCH_GAS_CAP),                        # capped
        (5_000_000, 5_000_000),                                   # never below the estimate
    ):
        w3, acct, contract = _fakes(allowance=10**30)
        contract.functions.createBatch.return_value.build_transaction.return_value = {"from": ADDR, "gas": estimate}
        with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
            c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
        assert acct.sign_transaction.call_args.args[0]["gas"] == expected, estimate


def test_receipt_timeout_on_approve_is_a_plain_failure():
    """approve moves no BZZ and createBatch was never sent, so nothing is pending."""
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, contract = _fakes(allowance=0)
    w3.eth.wait_for_transaction_receipt.side_effect = TimeExhausted("slow")
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
        with pytest.raises(GnosisChainError, match="approve"):
            c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    contract.functions.createBatch.assert_not_called()


def test_rpc_error_on_approve_receipt_is_a_plain_failure():
    """Any error while waiting for the approve receipt, not only a timeout, is a failure.

    approve moves no BZZ and createBatch is never sent, so nothing is pending.
    """
    c = GnosisChainClient(rpc_url="x", private_key=KEY, chain_id=100)
    w3, acct, contract = _fakes(allowance=0)
    w3.eth.wait_for_transaction_receipt.side_effect = ConnectionError("RPC endpoint closed the connection")
    with patch.object(GnosisChainClient, "_connect", return_value=(w3, acct)):
        with pytest.raises(GnosisChainError, match="approve .* not confirmed$"):
            c._create_batch_sync(OWNER, 1000, 17, 16, False, NONCE)
    contract.functions.createBatch.assert_not_called()
