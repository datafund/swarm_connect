"""A for-owner failure before createBatch is sent is a plain failure (#776).

Before createBatch is broadcast, the chain client reads from the RPC (the
connection check, the signer's `latest` and `pending` nonces, the BZZ
allowance) and signs. An exception from one of them used to escape as
itself, neither a GnosisChainError nor a TransactionPending, and reached the
route's catch-all: the spend hold was kept, the cost was counted as uncertain
spend and the caller got a bare 500, although nothing had been sent and no
BZZ could have moved. They are now GnosisChainError, answered like any other
failure with nothing sent: the hold is given back, nothing is counted as
uncertain, an unpaid caller gets 502 CREATE_BATCH_FAILED and a paid one the
paid-non-delivery answer.

An approve sent before createBatch moves no BZZ, so a failure after it and
before createBatch is sent (signing createBatch) is a plain failure too. A
failure of send_raw_transaction itself is still unclassified (#775): the
hold is kept and counted as uncertain.
"""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from app.api.endpoints import stamps_for_owner as ep
from app.core.config import settings
from app.services import gnosis_chain
from app.services.gnosis_chain import GnosisChainClient, GnosisChainError
from tests.test_for_owner_paid_failures import (  # noqa: F401
    BODY, TX, _app, _post, fac, tracker,
)
from tests.test_gnosis_chain import KEY, _Chain
from tests.test_gnosis_rpc_log_secrets import MARKER, PLANTED, RPC_URL, _http_error

EXPECTED = "HTTPError: HTTP 429"  # exc_text() of the planted error


def _uncertain():
    return REGISTRY.get_sample_value(
        "gateway_spend_uncertain_bzz_total", {"operation": "for-owner"}) or 0.0


def _fail_after(n, make):
    """A side effect that answers like the fake chain n times, then raises."""
    calls = []

    def wrap(real):
        def side_effect(*a, **kw):
            calls.append(a)
            if len(calls) > n:
                raise make()
            return real(*a, **kw)
        return side_effect
    return wrap


# Each failure point: how to break the fake chain, the message the chain
# client raises, and the transactions broadcast before it.
def _nonce(chain, client):
    # check_signer_available reads both nonces first; createBatch's own check fails.
    chain.w3.eth.get_transaction_count.side_effect = _fail_after(2, _http_error)(
        chain.w3.eth.get_transaction_count.side_effect)


def _connection(chain, client):
    # The connection check of check_signer_available passes; createBatch's fails.
    chain.w3.is_connected.side_effect = _fail_after(1, _http_error)(lambda *a: True)


def _allowance(chain, client):
    chain.contract.functions.allowance.return_value.call.side_effect = (
        lambda *a: (_ for _ in ()).throw(_http_error()))


def _sign(chain, client):
    chain.acct.sign_transaction.side_effect = lambda tx: (_ for _ in ()).throw(_http_error())


def _sign_approve(chain, client):
    chain.allowance = 0
    _sign(chain, client)


def _sign_after_approve(chain, client):
    # The approve is signed, sent and confirmed; signing createBatch fails.
    chain.allowance = 0
    real = chain.acct.sign_transaction.side_effect
    chain.acct.sign_transaction.side_effect = (
        lambda tx: real(tx) if tx["kind"] == "approve" else (_ for _ in ()).throw(_http_error()))


POINTS = {
    "connection": (_connection, f"cannot connect to Gnosis RPC (chain_id 100): {EXPECTED}", []),
    "nonce": (_nonce, f"could not read the signer's nonces: {EXPECTED}", []),
    "allowance": (_allowance, f"could not read the allowance: {EXPECTED}", []),
    "sign": (_sign, f"could not sign transaction: {EXPECTED}", []),
    "sign_approve": (_sign_approve, f"could not sign transaction: {EXPECTED}", []),
    "sign_after_approve": (_sign_after_approve, f"could not sign transaction: {EXPECTED}", ["approve"]),
}


@pytest.fixture
def chain(monkeypatch, tracker):  # noqa: F811
    """A real chain client on a fake chain, with a key in its RPC URL.

    _connect is the real one, on the fake web3, so its connection check runs.
    """
    monkeypatch.setattr(settings, "GNOSIS_RPC_URL", RPC_URL)
    monkeypatch.setattr(settings, "STAMP_PURCHASE_FOR_OTHERS_ENABLED", True)
    monkeypatch.setattr(settings, "STAMP_FOR_OTHERS_REQUIRE_WHITELIST", False)
    c = _Chain(allowance=10**30)
    client = GnosisChainClient(rpc_url=RPC_URL, private_key=KEY, chain_id=100,
                               postage_stamp="0x" + "2" * 40, bzz_token="0x" + "3" * 40)
    client._w3, client._acct = c.w3, c.acct
    client.preflight = AsyncMock(return_value={"is_critical": False, "warnings": []})
    with patch.object(ep, "gnosis_chain_client", client), \
         patch.object(gnosis_chain, "SIGNER_LOCK_TIMEOUT_SECONDS", 0.05):
        yield c, client


def _unpaid_app():
    """x402 off: the route's settle is a no-op, nothing is collected."""
    app = FastAPI()
    app.include_router(ep.router, prefix="/api/v1/stamps")
    return app


def _post_unpaid():
    return TestClient(_unpaid_app(), raise_server_exceptions=False).post(
        "/api/v1/stamps/for-owner", json=BODY)


def _assert_clean(caplog, r):
    # caplog.text holds every record as formatted, tracebacks included.
    for leak in (PLANTED, MARKER, "127.0.0.1", "rpcpath", "apikey"):
        assert leak not in caplog.text, caplog.text
        assert leak not in r.text, r.text
    for rec in caplog.records:
        assert rec.exc_info is None, rec.getMessage()


def _kinds(chain):
    return [kind for _, kind in chain.events]


@pytest.mark.parametrize("point", sorted(POINTS))
def test_chain_client_raises_gnosis_chain_error(point, chain):
    import asyncio
    c, client = chain
    breaks, message, sent = POINTS[point]
    breaks(c, client)
    asyncio.run(client.check_signer_available())  # the route's check comes first
    with pytest.raises(GnosisChainError) as info:
        asyncio.run(client.create_batch("0x" + "1" * 40, 24000, 17))
    assert str(info.value) == message
    assert type(info.value) is GnosisChainError
    assert _kinds(c) == sent
    assert not client._signer_lock.locked()


@pytest.mark.parametrize("point", sorted(POINTS))
def test_unpaid_presend_failure_releases_the_hold(point, chain, tracker, caplog):  # noqa: F811
    c, client = chain
    breaks, message, sent = POINTS[point]
    breaks(c, client)
    uncertain = _uncertain()
    with patch("app.services.swarm_api.get_chainstate",
               new=AsyncMock(return_value={"currentPrice": "24000"})), \
         patch.object(ep, "record_purchase") as record, \
         patch.object(ep, "stamp_ownership_manager"), \
         caplog.at_level(logging.INFO):
        r = _post_unpaid()
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["code"] == "CREATE_BATCH_FAILED"
    assert tracker.snapshot()["gateway_spent"] == 0.0
    assert _uncertain() == uncertain
    assert f"for-owner: createBatch failed: GnosisChainError: {message}" in caplog.text
    _assert_clean(caplog, r)
    assert _kinds(c) == sent
    record.assert_not_called()


@pytest.mark.parametrize("point", sorted(POINTS))
def test_paid_presend_failure_is_a_paid_non_delivery(point, fac, tracker, chain, caplog):  # noqa: F811
    c, client = chain
    breaks, message, sent = POINTS[point]
    breaks(c, client)
    uncertain = _uncertain()
    with caplog.at_level(logging.INFO):
        r = _post(TestClient(_app(fac), raise_server_exceptions=False))
    assert r.status_code == 500, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    assert detail["transaction"] == TX
    assert fac.settle.await_count == 1
    assert tracker.snapshot()["gateway_spent"] == 0.0
    assert _uncertain() == uncertain
    assert f"for-owner: createBatch failed: GnosisChainError: {message}" in caplog.text
    _assert_clean(caplog, r)
    assert _kinds(c) == sent


def test_signer_busy_is_still_signer_busy(chain):
    """The nonce check's own refusal is not rewrapped as a plain failure."""
    import asyncio
    from app.services.gnosis_chain import SignerBusy
    c, client = chain
    c.sent = [0]  # pending nonce 1, latest 0
    with pytest.raises(SignerBusy):
        asyncio.run(client.create_batch("0x" + "1" * 40, 24000, 17))


# --- the boundary: a failure once createBatch may have been sent ---

@pytest.mark.parametrize("paid", [False, True])
def test_send_failure_still_keeps_the_hold_as_uncertain(paid, fac, tracker, chain):  # noqa: F811
    """send_raw_transaction failing may have reached the node (#775): unchanged."""
    c, client = chain
    real = c.w3.eth.send_raw_transaction.side_effect
    c.w3.eth.send_raw_transaction.side_effect = (
        lambda tx: real(tx) if tx["kind"] == "approve" else (_ for _ in ()).throw(OSError("reset")))
    uncertain = _uncertain()
    with patch("app.services.swarm_api.get_chainstate",
               new=AsyncMock(return_value={"currentPrice": "24000"})):
        r = (_post(TestClient(_app(fac), raise_server_exceptions=False)) if paid
             else _post_unpaid())
    assert r.status_code == 500, r.text
    assert tracker.snapshot()["gateway_spent"] > 0
    assert _uncertain() > uncertain
