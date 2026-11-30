"""A createBatch that was broadcast is reported as pending whatever ends the receipt wait.

Not only web3's receipt timeout: an RPC error while polling for the receipt
also leaves a transaction that may mine. The caller gets the 202 pending
answer with the transaction hash and batch ID, and the batch is recorded.
"""
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from tests.test_gnosis_chain import OWNER, _Chain

CHAINSTATE = {"currentPrice": "24000", "block": 1, "chainTip": 1, "totalAmount": "1"}


def test_rpc_error_during_receipt_wait_is_reported_as_pending(monkeypatch):
    from app.api.endpoints import stamps_for_owner as ep
    monkeypatch.setattr(settings, "STAMP_PURCHASE_FOR_OTHERS_ENABLED", True)
    monkeypatch.setattr(settings, "STAMP_FOR_OTHERS_REQUIRE_WHITELIST", False)
    chain = _Chain(allowance=10**30)   # createBatch is the only transaction

    def receipt(txh, timeout):
        raise ConnectionError("RPC endpoint closed the connection")

    chain.w3.eth.wait_for_transaction_receipt.side_effect = receipt
    client_obj = ep.gnosis_chain_client
    app = FastAPI()
    app.include_router(ep.router, prefix="/api/v1/stamps")
    with patch("app.services.swarm_api.get_chainstate", new=AsyncMock(return_value=CHAINSTATE)), \
         patch.object(type(client_obj), "is_configured", new=property(lambda self: True)), \
         patch.object(type(client_obj), "_connect", return_value=(chain.w3, chain.acct)), \
         patch.object(client_obj, "preflight", new=AsyncMock(return_value={"is_critical": False, "warnings": []})), \
         patch.object(ep, "record_purchase") as record, \
         patch.object(ep, "stamp_ownership_manager") as registry:
        r = TestClient(app, raise_server_exceptions=False).post(
            "/api/v1/stamps/for-owner", json={"owner": OWNER, "depth": 17, "duration_hours": 24})

    assert [kind for _, kind in chain.events] == ["createBatch"]
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["txHash"] == "0x" + "12" * 32
    assert body["confirmed"] is False
    record.assert_called_once_with(body["batchID"])
    registry.register_stamp.assert_called_once()


def test_rpc_error_during_approve_receipt_wait_releases_the_hold(monkeypatch):
    """An approve receipt-wait error is a plain failure: createBatch is not sent.

    No BZZ moved, so the spend hold is given back and the unpaid caller gets
    502 CREATE_BATCH_FAILED, not the 202 pending answer.
    """
    from app.api.endpoints import stamps_for_owner as ep
    from app.services.spend_budget import spend_budget_tracker
    monkeypatch.setattr(settings, "STAMP_PURCHASE_FOR_OTHERS_ENABLED", True)
    monkeypatch.setattr(settings, "STAMP_FOR_OTHERS_REQUIRE_WHITELIST", False)
    chain = _Chain(allowance=0)   # approve is sent first

    def receipt(txh, timeout):
        raise ConnectionError("RPC endpoint closed the connection")

    chain.w3.eth.wait_for_transaction_receipt.side_effect = receipt
    holds = []
    real_reserve = spend_budget_tracker.reserve_spend

    def reserve(*args, **kwargs):
        result = real_reserve(*args, **kwargs)
        holds.append(result[0])
        return result

    client_obj = ep.gnosis_chain_client
    app = FastAPI()
    app.include_router(ep.router, prefix="/api/v1/stamps")
    with patch("app.services.swarm_api.get_chainstate", new=AsyncMock(return_value=CHAINSTATE)), \
         patch.object(type(client_obj), "is_configured", new=property(lambda self: True)), \
         patch.object(type(client_obj), "_connect", return_value=(chain.w3, chain.acct)), \
         patch.object(client_obj, "preflight", new=AsyncMock(return_value={"is_critical": False, "warnings": []})), \
         patch.object(spend_budget_tracker, "reserve_spend", side_effect=reserve), \
         patch.object(spend_budget_tracker, "release_hold",
                      wraps=spend_budget_tracker.release_hold) as release, \
         patch.object(ep, "record_purchase") as record, \
         patch.object(ep, "stamp_ownership_manager") as registry:
        r = TestClient(app, raise_server_exceptions=False).post(
            "/api/v1/stamps/for-owner", json={"owner": OWNER, "depth": 17, "duration_hours": 24})

    assert [kind for _, kind in chain.events] == ["approve"]
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["code"] == "CREATE_BATCH_FAILED"
    assert len(holds) == 1 and holds[0] is not None
    release.assert_called_once_with(holds[0])
    assert holds[0].released
    record.assert_not_called()
    registry.register_stamp.assert_not_called()
