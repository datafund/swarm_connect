"""Payment invariants on the paid path: how much, and once per key.

- The Idempotency-Key store never frees a key whose payment was taken (cap)
  and never lets a request whose claim has lapsed settle.
- A final result reported while its request was still open is kept.
- A stamp extension spends the amount that was priced.
- The offer in micro-units is the exact price, not one below it.
- A settle refusal is definite only for an ASCII listed code.
- The credit top-up is refused before payment while chunk upload is off.
"""
import asyncio
import base64
import json
import secrets
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

import app.x402.idempotency as idem
from app.core.config import settings
from app.services import swarm_api
from app.x402 import pricing, settlement
from app.x402.dependency import require_x402_payment
from app.x402.idempotency import IdempotencyStore, entry_id, idempotency_store
from app.x402.middleware import X402Middleware, decode_payment_header
from app.x402.models_v1 import SettleResponse, VerifyResponse
from app.x402.ratelimit import reset_rate_limiter
from app.x402.settlement import (authorization_key, outcome_unknown, replay_guard, settle_payment,
                                 settle_refusal_is_definite)
from tests.x402_v2_builders import authorization, header_for, v1_payload

ALICE = "0x" + "a1" * 20
PAY_TO = "0x" + "c3" * 20
PATH = "/api/v1/stamps/"
BATCH = "e" * 64
FUNDS_OK = {"sufficient": True, "wallet_balance_bzz": 100.0, "required_bzz": 0.01, "shortfall_bzz": 0.0}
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
    first_auth = []

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            h = lambda: {"X-PAYMENT": pay(), "Idempotency-Key": "k1"}
            body = {"depth": 17, "slow": True}
            first_headers = h()
            first_auth.append(authorization_key(decode_payment_header(first_headers["X-PAYMENT"])))
            first = asyncio.create_task(c.post(PATH, json=body, headers=first_headers))
            while eid not in idempotency_store._pending:
                await asyncio.sleep(0.01)
            first_token = idempotency_store._pending[eid][2]
            assert replay_guard.is_reserved(first_auth[0])     # the key below is the one in use
            monkeypatch.setattr(idem.time, "time", lambda: real_time() + idem.IN_FLIGHT_TIMEOUT_SECONDS + 1)
            second = asyncio.create_task(c.post(PATH, json=body, headers=h()))
            while idempotency_store._pending.get(eid, (None, None, first_token))[2] == first_token:
                await asyncio.sleep(0.01)
            gate.set()
            return await first, await second

    first, second = asyncio.run(run())
    assert first.status_code == 503 and second.status_code == 201
    assert fac.settle.await_count == 1 and len(bought) == 1
    # Refused as a state failure, its authorization released and its
    # write-ahead taken back (in the background), so nothing marks it as
    # possibly charged.
    assert _code(first) == "PAYMENT_STATE_UNAVAILABLE"
    key = first_auth[0]
    assert key is not None and not replay_guard.is_reserved(key)
    kid = settlement._key_id(key)

    def left():
        return kid in outcome_unknown._entries or kid in outcome_unknown._unasked

    for _ in range(200):
        if not left():
            break
        time.sleep(0.01)
    assert not left() and not outcome_unknown.in_flight(key) and not outcome_unknown.contains(key)


def test_unsettled_handler_whose_key_was_claimed_by_a_retry_is_not_settled_after_its_work(fac, monkeypatch):
    """The same lapse on the middleware's settlement after the work (a 2xx whose
    handler did not call settle_payment): the first answer is withheld, unpaid,
    and only the retry is settled."""
    from app.x402.settlement import payment_state_unavailable_detail
    gate = asyncio.Event()
    router = APIRouter()
    done = []

    @router.post("/", status_code=201)
    async def work(request: Request, body: dict):
        await gate.wait()
        done.append(secrets.token_hex(32))
        return {"batchID": done[-1]}

    app = _gateway(fac, router, "/api/v1/stamps")
    eid = entry_id(ALICE, "POST", PATH, "k1")
    real_time = idem.time.time
    first_auth = []

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            h = lambda: {"X-PAYMENT": pay(), "Idempotency-Key": "k1"}
            first_headers = h()
            first_auth.append(authorization_key(decode_payment_header(first_headers["X-PAYMENT"])))
            first = asyncio.create_task(c.post(PATH, json={"depth": 17}, headers=first_headers))
            while eid not in idempotency_store._pending:
                await asyncio.sleep(0.01)
            first_token = idempotency_store._pending[eid][2]
            assert replay_guard.is_reserved(first_auth[0])     # the key below is the one in use
            monkeypatch.setattr(idem.time, "time", lambda: real_time() + idem.IN_FLIGHT_TIMEOUT_SECONDS + 1)
            second = asyncio.create_task(c.post(PATH, json={"depth": 17}, headers=h()))
            while idempotency_store._pending.get(eid, (None, None, first_token))[2] == first_token:
                await asyncio.sleep(0.01)
            gate.set()
            return await first, await second

    first, second = asyncio.run(run())
    assert first.status_code == 503 and second.status_code == 201, (first.text, second.text)
    assert _code(first) == "PAYMENT_STATE_UNAVAILABLE"
    assert first.json()["detail"] == payment_state_unavailable_detail(work_ran=True)
    assert fac.settle.await_count == 1 and len(done) == 2
    key = first_auth[0]
    assert key is not None and not replay_guard.is_reserved(key)
    kid = settlement._key_id(key)

    def left():
        return kid in outcome_unknown._entries or kid in outcome_unknown._unasked

    for _ in range(200):
        if not left():
            break
        time.sleep(0.01)
    assert not left() and not outcome_unknown.in_flight(key) and not outcome_unknown.contains(key)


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


# --- extend spends the priced amount ----------------------------------------


def _moving_chain_price():
    """24000 at the first read (the quote), 48000 at every later read."""
    reads = []

    async def get_chainstate():
        reads.append(1)
        return {"currentPrice": "24000" if len(reads) == 1 else "48000",
                "minimumValidityBlocks": 17280, "block": 100}
    return get_chainstate


def test_paid_extend_tops_up_the_amount_that_was_priced(x402_on):
    from app.api.endpoints import stamps
    from app.services.stamp_ownership import stamp_ownership_manager
    stamp_ownership_manager.register_stamp(batch_id=BATCH, owner=ALICE, mode="paid", source="direct_purchase")
    f = _facilitator()
    extend = AsyncMock(return_value=BATCH)
    priced_amount = swarm_api.calculate_stamp_amount(48, 24000, minimum_validity_blocks=17280)
    offer = {"scheme": "exact", "network": "base-sepolia", "payTo": PAY_TO, "maxAmountRequired": "1"}
    auth = authorization(offer, payer=ALICE, nonce="0x" + secrets.token_hex(32))
    with patch("app.x402.dependency._get_facilitator_client", return_value=f), \
         patch("app.services.swarm_api.get_all_stamps_processed",
               new=AsyncMock(return_value=[{"batchID": BATCH, "depth": 20}])), \
         patch("app.services.swarm_api.get_chainstate", new=_moving_chain_price()), \
         patch("app.services.swarm_api.check_sufficient_funds", new=AsyncMock(return_value=FUNDS_OK)), \
         patch("app.services.swarm_api.extend_postage_stamp", new=extend), \
         patch("app.api.endpoints.stamps.get_batch_expiry", new=AsyncMock(return_value=None)):
        r = TestClient(_gateway(f, stamps.router, "/api/v1/stamps")).patch(
            f"/api/v1/stamps/{BATCH}/extend", json={"duration_hours": 48},
            headers=header_for(1, v1_payload(offer, auth)))
    assert r.status_code == 200, r.text
    assert f.settle.await_count == 1
    assert extend.await_args.kwargs["amount"] == priced_amount


def test_paid_extend_recalculates_when_the_priced_depth_no_longer_matches(x402_on):
    """The priced amount is only for the batch and depth it was priced at: a
    depth that changed before the handler's lookup gets the amount recalculated."""
    from app.api.endpoints import stamps
    from app.services.stamp_ownership import stamp_ownership_manager
    stamp_ownership_manager.register_stamp(batch_id=BATCH, owner=ALICE, mode="paid", source="direct_purchase")
    f = _facilitator()
    extend = AsyncMock(return_value=BATCH)
    listings = iter([[{"batchID": BATCH, "depth": 20}], [{"batchID": BATCH, "depth": 21}]])
    recalculated = swarm_api.calculate_stamp_amount(48, 48000, minimum_validity_blocks=17280)
    assert recalculated != swarm_api.calculate_stamp_amount(48, 24000, minimum_validity_blocks=17280)
    offer = {"scheme": "exact", "network": "base-sepolia", "payTo": PAY_TO, "maxAmountRequired": "1"}
    auth = authorization(offer, payer=ALICE, nonce="0x" + secrets.token_hex(32))
    with patch("app.x402.dependency._get_facilitator_client", return_value=f), \
         patch("app.services.swarm_api.get_all_stamps_processed",
               new=AsyncMock(side_effect=lambda *a, **kw: next(listings))), \
         patch("app.services.swarm_api.get_chainstate", new=_moving_chain_price()), \
         patch("app.services.swarm_api.check_sufficient_funds", new=AsyncMock(return_value=FUNDS_OK)), \
         patch("app.services.swarm_api.extend_postage_stamp", new=extend), \
         patch("app.api.endpoints.stamps.get_batch_expiry", new=AsyncMock(return_value=None)):
        r = TestClient(_gateway(f, stamps.router, "/api/v1/stamps")).patch(
            f"/api/v1/stamps/{BATCH}/extend", json={"duration_hours": 48},
            headers=header_for(1, v1_payload(offer, auth)))
    assert r.status_code == 200, r.text
    assert extend.await_args.kwargs["amount"] == recalculated


def test_free_tier_extend_tops_up_a_fresh_amount_not_the_priced_one(x402_on, monkeypatch):
    """Pricing runs for a free-tier request too and records the priced amount;
    only a paid extension may use it. The free tier is not charged that price,
    so it gets the amount recalculated from the current chain price."""
    from app.api.endpoints import stamps
    from app.services.stamp_ownership import stamp_ownership_manager
    monkeypatch.setattr(settings, "X402_FREE_TIER_ENABLED", True)
    stamp_ownership_manager.register_stamp(batch_id=BATCH, owner="shared", mode="free", source="direct_purchase")
    f = _facilitator()
    extend = AsyncMock(return_value=BATCH)
    fresh = swarm_api.calculate_stamp_amount(48, 48000, minimum_validity_blocks=17280)
    assert fresh != swarm_api.calculate_stamp_amount(48, 24000, minimum_validity_blocks=17280)
    with patch("app.x402.dependency._get_facilitator_client", return_value=f), \
         patch("app.services.swarm_api.get_all_stamps_processed",
               new=AsyncMock(return_value=[{"batchID": BATCH, "depth": 20}])), \
         patch("app.services.swarm_api.get_chainstate", new=_moving_chain_price()), \
         patch("app.services.swarm_api.check_sufficient_funds", new=AsyncMock(return_value=FUNDS_OK)), \
         patch("app.services.swarm_api.extend_postage_stamp", new=extend), \
         patch("app.api.endpoints.stamps.get_batch_expiry", new=AsyncMock(return_value=None)):
        r = TestClient(_gateway(f, stamps.router, "/api/v1/stamps")).patch(
            f"/api/v1/stamps/{BATCH}/extend", json={"duration_hours": 48},
            headers={"X-Payment-Mode": "free"})
    assert r.status_code == 200, r.text
    assert r.headers.get("X-Payment-Mode") == "free-tier"
    assert f.verify.await_count == 0 and f.settle.await_count == 0
    assert extend.await_args.kwargs["amount"] == fresh


# --- micro-unit conversion ---------------------------------------------------


def test_offer_in_micro_units_is_the_exact_price(x402_on, monkeypatch):
    from app.api.endpoints import chunks
    monkeypatch.setattr(settings, "CHUNK_UPLOAD_ENABLED", True)
    price_usd = pricing.calculate_bandwidth_price_usd(107 * 1_000_000)["price_usd"]
    assert price_usd == 0.01605
    f = _facilitator()
    with patch("app.x402.dependency._get_facilitator_client", return_value=f):
        r = TestClient(_gateway(f, chunks.router, "/api/v1/chunks")).post("/api/v1/chunks/credit?mb=107")
    assert r.status_code == 402
    assert r.json()["detail"]["accepts"][0]["maxAmountRequired"] == "16050"


# --- settle refusal classification ------------------------------------------


def test_settle_refusal_with_a_non_ascii_reason_is_not_definite():
    listed = "invalid_exact_evm_token_name_mismatch"
    assert settle_refusal_is_definite(listed, None) is True
    kelvin = listed.replace("k", "K")      # KELVIN SIGN lower-cases to "k"
    assert kelvin.lower() == listed
    assert settle_refusal_is_definite(kelvin, None) is False


def test_settle_refusal_padded_with_a_non_ascii_space_is_not_definite():
    """The ASCII check comes before strip(), which also removes U+00A0."""
    listed = "invalid_exact_evm_token_name_mismatch"
    assert settle_refusal_is_definite(f" {listed} ", None) is True
    assert settle_refusal_is_definite(f"\u00a0{listed}\u00a0", None) is False


# --- chunk credit while chunk upload is off ---------------------------------


def test_credit_top_up_is_refused_before_payment_while_chunk_upload_is_off(x402_on, monkeypatch):
    """A stored result for the credit route is not replayed once the feature is
    off: the request gets the route's 404 before it is verified or looked up."""
    from app.api.endpoints import chunks
    monkeypatch.setattr(settings, "CHUNK_UPLOAD_ENABLED", True)
    f = _facilitator()
    monkeypatch.setattr("app.x402.dependency._get_facilitator_client", lambda: f)
    client = TestClient(_gateway(f, chunks.router, "/api/v1/chunks"))
    url = "/api/v1/chunks/credit?mb=100"
    first = client.post(url, headers={"X-PAYMENT": pay(), "Idempotency-Key": "c1"})
    assert first.status_code == 201, first.text
    assert f.verify.await_count == 1 and f.settle.await_count == 1

    monkeypatch.setattr(settings, "CHUNK_UPLOAD_ENABLED", False)
    retry = client.post(url, headers={"X-PAYMENT": pay(), "Idempotency-Key": "c1"})
    assert retry.status_code == 404, retry.text
    assert "Idempotent-Replayed" not in retry.headers
    assert f.verify.await_count == 1 and f.settle.await_count == 1


def test_credit_top_up_without_payment_gets_404_not_an_offer_while_chunk_upload_is_off(x402_on, monkeypatch):
    """No 402 is offered for a disabled route, and nothing is priced or verified."""
    from app.api.endpoints import chunks
    monkeypatch.setattr(settings, "CHUNK_UPLOAD_ENABLED", False)
    f = _facilitator()
    monkeypatch.setattr("app.x402.dependency._get_facilitator_client", lambda: f)
    price = AsyncMock(return_value={"price_usd": 0.02, "description": "t"})
    monkeypatch.setattr("app.x402.dependency._calculate_price_for_request", price)
    r = TestClient(_gateway(f, chunks.router, "/api/v1/chunks")).post("/api/v1/chunks/credit?mb=100")
    assert r.status_code == 404, r.text
    assert "accepts" not in r.text
    assert price.await_count == 0
    assert f.verify.await_count == 0 and f.settle.await_count == 0


def test_credit_top_up_on_the_free_tier_uses_no_slot_while_chunk_upload_is_off(x402_on, monkeypatch):
    from app.api.endpoints import chunks
    from app.x402 import dependency
    monkeypatch.setattr(settings, "CHUNK_UPLOAD_ENABLED", False)
    monkeypatch.setattr(settings, "X402_FREE_TIER_ENABLED", True)
    f = _facilitator()
    monkeypatch.setattr("app.x402.dependency._get_facilitator_client", lambda: f)
    slots = MagicMock(wraps=dependency.check_rate_limit)
    monkeypatch.setattr("app.x402.dependency.check_rate_limit", slots)
    r = TestClient(_gateway(f, chunks.router, "/api/v1/chunks")).post(
        "/api/v1/chunks/credit?mb=100", headers={"X-Payment-Mode": "free"})
    assert r.status_code == 404, r.text
    assert slots.call_count == 0
    assert f.verify.await_count == 0 and f.settle.await_count == 0
