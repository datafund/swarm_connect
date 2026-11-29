"""Payment invariants on the paid path: how much, and once per key.

- The Idempotency-Key store never frees a key whose payment was taken (cap)
  and never lets a request whose claim has lapsed settle.
- A final result reported while its request was still open is kept.
"""
import asyncio
import base64
import json
import secrets
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import app.x402.idempotency as idem
from app.core.config import settings
from app.x402.dependency import require_x402_payment
from app.x402.idempotency import IdempotencyStore, entry_id, idempotency_store
from app.x402.middleware import X402Middleware
from app.x402.models_v1 import SettleResponse, VerifyResponse
from app.x402.ratelimit import reset_rate_limiter
from app.x402.settlement import settle_payment

ALICE = "0x" + "a1" * 20
PAY_TO = "0x" + "c3" * 20
PATH = "/api/v1/stamps/"
FINAL = json.dumps({"batchID": "ab" * 32, "message": "Postage stamp purchased successfully"}).encode()


def pay(payer=ALICE):
    payload = {"x402Version": 1, "scheme": "exact", "network": "base-sepolia", "payload": {
        "signature": "0x" + "ab" * 65,
        "authorization": {"from": payer, "to": PAY_TO, "value": "100000", "validAfter": "0",
                          "validBefore": "9999999999", "nonce": "0x" + secrets.token_hex(32)}}}
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _facilitator():
    f = MagicMock()
    f.verify = AsyncMock(side_effect=lambda payment, **kw: VerifyResponse(
        isValid=True, payer=payment.payload.authorization.from_))
    f.settle = AsyncMock(side_effect=lambda **kw: SettleResponse(
        success=True, transaction="0x" + secrets.token_hex(32)))
    return f


@pytest.fixture
def x402_on(monkeypatch):
    monkeypatch.setattr(settings, "X402_ENABLED", True)
    monkeypatch.setattr(settings, "X402_PAY_TO_ADDRESS", PAY_TO)
    monkeypatch.setattr(settings, "X402_NETWORK", "base-sepolia")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 0)
    reset_rate_limiter()
    yield
    reset_rate_limiter()


@pytest.fixture
def fac(x402_on):
    """An honest facilitator and a fixed price, for a stand-in paid route."""
    f = _facilitator()
    with patch("app.x402.dependency._get_facilitator_client", return_value=f), \
         patch("app.x402.dependency._calculate_price_for_request",
               new=AsyncMock(return_value={"price_usd": 0.02, "description": "t"})):
        yield f


def _gateway(f, router, prefix):
    app = FastAPI()
    app.include_router(router, prefix=prefix, dependencies=[Depends(require_x402_payment)])
    app.add_middleware(X402Middleware, facilitator_client=f)
    return app


def _stand_in(fac, before_settle=None, after_settle=None):
    """POST /api/v1/stamps/ : (wait) -> settle -> (hook) -> 'buy' a new batch."""
    router = APIRouter()
    bought = []

    @router.post("/", status_code=201)
    async def buy(request: Request, body: dict):
        if before_settle is not None and body.get("slow"):
            await before_settle.wait()
        await settle_payment(request)
        if after_settle is not None:
            await after_settle(request, body)
        if body.get("fail") == "500":
            raise HTTPException(status_code=500, detail="bee refused")
        bought.append(secrets.token_hex(32))
        return {"batchID": bought[-1]}

    return _gateway(fac, router, "/api/v1/stamps"), bought


def _keyed(client, key, body=None):
    return client.post(PATH, json=body if body is not None else {"depth": 17},
                       headers={"X-PAYMENT": pay(), "Idempotency-Key": key})


def _code(response):
    detail = response.json().get("detail")
    return detail.get("code") if isinstance(detail, dict) else None


# --- the Idempotency-Key store ----------------------------------------------


def test_idempotency_cap_never_frees_a_paid_key(fac, monkeypatch):
    """With the cap full of paid requests that did not complete, a new key is
    refused unpaid, and a retry of the oldest paid key is still not charged."""
    monkeypatch.setattr(settings, "X402_IDEMPOTENCY_MAX_ENTRIES", 2)
    app, _ = _stand_in(fac)
    c = TestClient(app, raise_server_exceptions=False)
    failing = {"depth": 17, "fail": "500"}
    assert _keyed(c, "k1", failing).status_code == 500
    assert _keyed(c, "k2", failing).status_code == 500
    full = _keyed(c, "k3", failing)
    assert full.status_code == 503 and _code(full) == "IDEMPOTENCY_UNAVAILABLE"
    assert fac.settle.await_count == 2
    retry = _keyed(c, "k1", failing)
    assert retry.status_code == 409 and _code(retry) == "IDEMPOTENCY_KEY_SETTLED_PENDING"
    assert fac.settle.await_count == 2


def test_idempotency_store_cap_evicts_completed_entries_only(tmp_path, monkeypatch):
    from starlette.responses import JSONResponse
    monkeypatch.setattr(settings, "X402_IDEMPOTENCY_MAX_ENTRIES", 2)
    s = IdempotencyStore(state_file=str(tmp_path / "idem.json"))
    ids = [entry_id(ALICE, "POST", "/p", str(i)) for i in range(3)]
    for eid in ids[:2]:
        _, _, t = s.begin(eid, "h", "a")
        s.mark_settled(eid, t, "a", "0x" + "ab" * 32, persist="none")
        s.abandon(eid, t)
    assert s.begin(ids[2], "h", "a")[0] == "unavailable"
    assert s.begin(ids[0], "h", "retry")[0] == "settled"
    # Completed entries are still evicted, oldest first, to make room.
    s2 = IdempotencyStore(state_file=str(tmp_path / "idem2.json"))
    done = [entry_id(ALICE, "POST", "/p", f"d{i}") for i in range(3)]
    for eid in done:
        _, _, t = s2.begin(eid, "h", "a")
        s2.complete(eid, t, JSONResponse({}), persist="none")
    assert set(s2._entries) == set(done[1:])


def test_request_whose_key_was_claimed_by_a_retry_does_not_settle(fac, monkeypatch):
    """The first request's claim lapses and a retry claims the key. Only one of
    them is settled under the key; the first is refused unpaid."""
    gate = asyncio.Event()
    app, bought = _stand_in(fac, before_settle=gate)
    eid = entry_id(ALICE, "POST", PATH, "k1")
    real_time = idem.time.time

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            h = lambda: {"X-PAYMENT": pay(), "Idempotency-Key": "k1"}
            body = {"depth": 17, "slow": True}
            first = asyncio.create_task(c.post(PATH, json=body, headers=h()))
            while eid not in idempotency_store._pending:
                await asyncio.sleep(0.01)
            first_token = idempotency_store._pending[eid][2]
            monkeypatch.setattr(idem.time, "time", lambda: real_time() + idem.IN_FLIGHT_TIMEOUT_SECONDS + 1)
            second = asyncio.create_task(c.post(PATH, json=body, headers=h()))
            while idempotency_store._pending.get(eid, (None, None, first_token))[2] == first_token:
                await asyncio.sleep(0.01)
            gate.set()
            return await first, await second

    first, second = asyncio.run(run())
    assert first.status_code == 503 and second.status_code == 201
    assert fac.settle.await_count == 1 and len(bought) == 1


def test_final_result_reported_while_the_request_was_open_survives_its_failure(fac):
    async def report_then_fail(request, body):
        idem.resolve_idempotent_result(request.state.x402_idempotency_id, 201, FINAL)
        raise HTTPException(status_code=500, detail="request ended without a 2xx")

    app, _ = _stand_in(fac, after_settle=report_then_fail)
    c = TestClient(app, raise_server_exceptions=False)
    assert _keyed(c, "k1").status_code == 500
    retry = _keyed(c, "k1")
    assert retry.status_code == 201 and retry.content == FINAL
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert fac.settle.await_count == 1
