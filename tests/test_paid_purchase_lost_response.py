"""A paid stamp purchase whose Bee response is lost after settlement (#400).

Bee's POST /stamps waits for the on-chain transaction. If it times out after
the payment settled, the batch may still have been bought: the gateway looks
for it by its purchase label, registers it to the payer, and returns it, or
answers 202 and finishes in the background.
"""
import asyncio
import base64
import json
import secrets
import types
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from app.x402.models_v1 import SettleResponse, VerifyResponse

from app.core.config import settings
from app.services import swarm_api
from app.services.stamp_ownership import stamp_ownership_manager
from app.x402.dependency import require_x402_payment
from app.x402.middleware import X402Middleware
from app.x402.ratelimit import reset_rate_limiter
from tests.test_alpha_notice import SETTING_CASES as ALPHA_CASES, SETTING_IDS as ALPHA_IDS
from tests.test_alpha_notice import check_message as check_alpha_message, configure as configure_alpha

PAYER = "0x" + "c3" * 20
BATCH = "e" * 64


def pay():
    payload = {"x402Version": 1, "scheme": "exact", "network": "base-sepolia", "payload": {
        "signature": "0x" + "ab" * 65,
        "authorization": {"from": PAYER, "to": "0xpayee", "value": "100000", "validAfter": "0",
                          "validBefore": "9999999999", "nonce": "0x" + secrets.token_hex(32)}}}
    return base64.b64encode(json.dumps(payload).encode()).decode()


@pytest.fixture
def env(monkeypatch):
    from app.api.endpoints import stamps
    monkeypatch.setattr(settings, "X402_ENABLED", True)
    monkeypatch.setattr(settings, "X402_PAY_TO_ADDRESS", "0xpayee")
    monkeypatch.setattr(settings, "X402_NETWORK", "base-sepolia")
    monkeypatch.setattr(stamps, "_PENDING_FIRST_WAIT_SECONDS", 0)
    monkeypatch.setattr(stamp_ownership_manager, "_registry", {})
    monkeypatch.setattr(stamp_ownership_manager, "_save_state", lambda: None)
    reset_rate_limiter()
    fac = MagicMock()
    fac.verify = AsyncMock(side_effect=lambda payment, **kw: VerifyResponse(
        isValid=True, payer=payment.payload.authorization.from_))
    fac.settle = AsyncMock(return_value=SettleResponse(success=True, transaction="0x" + "ab" * 32))
    buy = AsyncMock(side_effect=httpx2.ReadTimeout("slow chain"))
    find = AsyncMock(return_value=BATCH)
    with patch("app.x402.dependency._get_facilitator_client", return_value=fac), \
         patch("app.x402.dependency._calculate_price_for_request",
               new=AsyncMock(return_value={"price_usd": 0.02, "description": "t"})), \
         patch("app.services.swarm_api.get_chainstate",
               new=AsyncMock(return_value={"currentPrice": "24000", "minimumValidityBlocks": 17280,
                                           "block": 180000})), \
         patch("app.services.swarm_api.check_sufficient_funds",
               new=AsyncMock(return_value={"sufficient": True, "wallet_balance_bzz": 10.0,
                                           "required_bzz": 0.01, "shortfall_bzz": 0.0})), \
         patch("app.services.swarm_api.purchase_postage_stamp", new=buy), \
         patch("app.services.swarm_api.find_purchased_batch", new=find):
        app = FastAPI()
        app.include_router(stamps.router, prefix="/api/v1/stamps", dependencies=[Depends(require_x402_payment)])
        app.add_middleware(X402Middleware, facilitator_client=fac)
        yield app, fac, buy, find
    reset_rate_limiter()


BODY = {"duration_hours": 24, "depth": 17}


def test_bee_timeout_after_settlement_returns_the_batch_found(env):
    app, fac, buy, find = env
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 201 and r.json()["batchID"] == BATCH
    assert stamp_ownership_manager.get_stamp_info(BATCH)["owner"] == PAYER
    # Looked up by the label the purchase was made with, which a paid
    # purchase always has.
    label = buy.await_args.kwargs["label"]
    assert label.startswith("paid-")
    assert find.await_args.args[:3] == (label, 17, buy.await_args.kwargs["amount"])
    assert find.await_args.args[4] == 180000       # chain block before the purchase
    assert fac.settle.await_count == 1


def test_caller_label_gets_a_unique_suffix(env):
    """A caller's label alone could match someone else's batch; the one sent to Bee is unique."""
    app, _, buy, find = env
    TestClient(app).post("/api/v1/stamps/", json={**BODY, "label": "mine"}, headers={"X-PAYMENT": pay()})
    sent = buy.await_args.kwargs["label"]
    assert sent.startswith("mine-") and len(sent) == len("mine-") + 12
    assert find.await_args.args[0] == sent


def test_found_batch_already_owned_is_not_taken(env):
    """A batch registered to someone else between the lookup and the claim is left alone."""
    app, fac, buy, find = env
    stamp_ownership_manager._registry[BATCH] = {"owner": "0x" + "d4" * 20, "mode": "paid"}
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 202
    assert stamp_ownership_manager.get_stamp_info(BATCH)["owner"] == "0x" + "d4" * 20


def test_lookup_error_is_not_found_yet(env):
    app, fac, buy, find = env
    find.side_effect = RuntimeError("bee listing down")
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 202 and r.json()["code"] == "PURCHASE_PENDING"


@pytest.mark.parametrize("bee_status,looked_up", [(502, True), (504, True), (500, False)])
def test_proxy_gateway_errors_are_unknown_outcomes(env, bee_status, looked_up):
    app, fac, buy, find = env
    req = httpx2.Request("POST", "http://bee/stamps/1/17")
    buy.side_effect = httpx2.HTTPStatusError("x", request=req, response=httpx2.Response(bee_status, request=req))
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert (r.status_code == 201) == looked_up
    assert find.await_count == (1 if looked_up else 0)


def _run_pending(app, find_results, key="k"):
    """First request (202), then wait for the background task, then a keyed retry."""
    from app.api.endpoints import stamps

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            h = lambda: {"X-PAYMENT": pay(), "Idempotency-Key": key}
            first = await c.post("/api/v1/stamps/", json=BODY, headers=h())
            for _ in range(200):
                if not stamps._PENDING_TASKS:
                    break
                await asyncio.sleep(0.01)
            retry = await c.post("/api/v1/stamps/", json=BODY, headers=h())
            return first, retry
    return asyncio.run(run())


def _audit(event):
    from app.x402.audit import AuditEventType, read_audit_log
    return read_audit_log(max_entries=1, event_type=AuditEventType(event))


def test_202_is_audited_with_what_is_needed_to_find_the_batch(env):
    app, fac, buy, find = env
    find.side_effect = [None, BATCH]
    first, _ = _run_pending(app, None)
    ev = _audit("purchase_pending")[0]
    assert ev["wallet_address"] == PAYER
    assert ev["data"]["label"] == first.json()["label"]
    assert ev["data"]["start_block"] == 180000 and ev["data"]["depth"] == 17
    assert ev["data"]["transaction_hash"] == "0x" + "ab" * 32


def _sent_nonce(fac):
    """The nonce of the first (settled) payment, canonical: lower-case, 0x."""
    return "0x" + str(fac.settle.await_args_list[0].kwargs["payment"].payload.authorization.nonce)[-64:].lower()


def test_pending_purchase_records_carry_the_nonce(env):
    """#553 review 2: purchase_pending, the late payment_delivered and a refund record
    all carry the authorization nonce, for matching an on-chain transfer."""
    app, fac, buy, find = env
    find.side_effect = [None, BATCH]
    first, _ = _run_pending(app, None)
    nonce = _sent_nonce(fac)
    assert _audit("purchase_pending")[0]["data"]["nonce"] == nonce
    assert _audit("payment_delivered")[0]["data"]["nonce"] == nonce


def test_pending_purchase_refund_record_carries_the_nonce(env):
    app, fac, buy, find = env
    find.side_effect = [None, None]
    first, _ = _run_pending(app, None, key="k-never-nonce")
    assert _audit("payment_failed")[0]["data"]["nonce"] == _sent_nonce(fac)


def test_never_found_records_a_refund_and_a_final_result(env):
    app, fac, buy, find = env
    find.side_effect = [None, None]
    first, retry = _run_pending(app, None, key="k-never")
    assert first.status_code == 202
    failed = _audit("payment_failed")[0]
    assert "after settlement: not found" in failed["data"]["reason"]
    assert retry.status_code == 500
    assert retry.json()["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    assert fac.settle.await_count == 1


@pytest.mark.parametrize("contact,terms", ALPHA_CASES, ids=ALPHA_IDS)
def test_never_found_names_the_contact_not_a_refund(env, monkeypatch, contact, terms):
    """#686: the final answer for a batch never found names the support contact."""
    app, fac, buy, find = env
    configure_alpha(monkeypatch, contact, terms)
    find.side_effect = [None, None]
    first, retry = _run_pending(app, None, key=f"k-never-{len(contact)}-{len(terms)}")
    assert retry.status_code == 500
    body = retry.json()
    assert set(body) == {"code", "message", "transaction", "x402_status"}
    assert body["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    assert body["x402_status"] == "settled_not_delivered"
    check_alpha_message(body["message"], contact, terms)


def test_interrupted_background_search_records_a_refund(env):
    from app.api.endpoints import stamps
    app, fac, buy, find = env

    calls = []

    async def lookup(*a, **kw):
        calls.append(1)
        if len(calls) > 1:          # the background search: still looking at shutdown
            await asyncio.sleep(3600)
        return None
    find.side_effect = lookup

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
            await asyncio.sleep(0.05)
            assert stamps._PENDING_TASKS, "the running search is held"
            for t in list(stamps._PENDING_TASKS):
                t.cancel()
            await asyncio.gather(*list(stamps._PENDING_TASKS), return_exceptions=True)
            return r
    assert asyncio.run(run()).status_code == 202
    assert "interrupted" in _audit("payment_failed")[0]["data"]["reason"]


def test_not_found_answers_202_then_registers_and_resolves_the_key(env):
    app, fac, buy, find = env
    find.side_effect = [None, BATCH]      # in the request, then in the background

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            h = lambda: {"X-PAYMENT": pay(), "Idempotency-Key": "k"}
            first = await c.post("/api/v1/stamps/", json=BODY, headers=h())
            for _ in range(100):
                if stamp_ownership_manager.get_stamp_info(BATCH):
                    break
                await asyncio.sleep(0.01)
            retry = await c.post("/api/v1/stamps/", json=BODY, headers=h())
            return first, retry

    first, retry = asyncio.run(run())
    assert first.status_code == 202
    body = first.json()
    assert body["code"] == "PURCHASE_PENDING"
    assert body["transaction"] == "0x" + "ab" * 32 and body["label"].startswith("paid-")
    assert stamp_ownership_manager.get_stamp_info(BATCH)["owner"] == PAYER
    # The retry gets the final result, and pays nothing.
    assert retry.status_code == 201 and retry.json()["batchID"] == BATCH
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert fac.settle.await_count == 1


def test_free_tier_timeout_is_still_a_502_without_lookup(env, monkeypatch):
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "X402_FREE_TIER_ENABLED", True)
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-Payment-Mode": "free"})
    assert r.status_code == 502
    find.assert_not_called()
    assert buy.await_args.kwargs["label"] is None


def test_batch_is_registered_even_if_bookkeeping_fails(env):
    app, _, buy, _ = env
    buy.side_effect = None
    buy.return_value = BATCH
    with patch("app.api.endpoints.stamps.record_purchase", side_effect=RuntimeError("boom")):
        r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 201 and r.json()["batchID"] == BATCH
    assert stamp_ownership_manager.get_stamp_info(BATCH)["owner"] == PAYER


# --- swarm_api ------------------------------------------------------------

def _bee(handler):
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))


def test_label_is_sent_as_query_parameter():
    """Bee reads the label from the query string and ignores a JSON body."""
    seen = []

    def handler(request):
        seen.append(request)
        return httpx2.Response(201, json={"batchID": BATCH})

    with patch("app.services.swarm_api.get_client", return_value=_bee(handler)):
        asyncio.run(swarm_api.purchase_postage_stamp(1000, 17, label="lbl"))
    assert seen[0].url.params["label"] == "lbl"


def _stamp(batch, label="lbl", depth=17, amount="1000", block=500):
    return {"batchID": batch, "label": label, "depth": depth, "amount": amount, "blockNumber": block}


@pytest.mark.parametrize("stamps,known,expected", [
    ([_stamp("a"), _stamp("b", label="other"), _stamp("c", depth=20)], set(), "a"),
    ([_stamp("a"), _stamp("b")], {"a"}, "b"),           # someone else's already
    ([_stamp("a"), _stamp("b")], set(), None),          # ambiguous: do not guess
    ([_stamp("a", amount="999")], set(), None),
    # Older than the purchase: an orphan with the same label, never this one.
    ([_stamp("a", block=499)], set(), None),
    ([_stamp("a", block=499), _stamp("b", block=501)], set(), "b"),
    # Bee's "recovered" batches are never matched: nothing ties one to this purchase.
    ([_stamp("a", label="recovered", block=600)], set(), None),
])
def test_find_purchased_batch(stamps, known, expected):
    with patch("app.services.swarm_api.get_local_stamps", new=AsyncMock(return_value=stamps)):
        got = asyncio.run(swarm_api.find_purchased_batch("lbl", 17, 1000, known.__contains__, 500, 0))
    assert got == expected


def test_find_purchased_batch_waits_for_the_node_to_see_it():
    lists = AsyncMock(side_effect=[[], [], [_stamp("a")]])
    with patch("app.services.swarm_api.get_local_stamps", new=lists):
        got = asyncio.run(swarm_api.find_purchased_batch("lbl", 17, 1000, lambda b: False, None, 5, interval=0.01))
    assert got == "a" and lists.await_count == 3


def test_find_purchased_batch_survives_a_failed_poll():
    lists = AsyncMock(side_effect=[RuntimeError("down"), [_stamp("a")]])
    with patch("app.services.swarm_api.get_local_stamps", new=lists):
        got = asyncio.run(swarm_api.find_purchased_batch("lbl", 17, 1000, lambda b: False, None, 5, interval=0.01))
    assert got == "a"


def test_register_stamp_refuses_or_logs_a_change_of_owner(tmp_path, caplog):
    from app.services.stamp_ownership import StampOwnershipManager
    m = StampOwnershipManager(state_file=str(tmp_path / "o.json"))
    assert m.register_stamp(BATCH, "0x" + "aa" * 20, "paid", "direct_purchase")
    assert not m.register_stamp(BATCH, "0x" + "bb" * 20, "paid", "direct_purchase", only_if_unowned=True)
    assert m.get_stamp_info(BATCH)["owner"] == "0x" + "aa" * 20
    m.register_stamp(BATCH, "0x" + "bb" * 20, "paid", "direct_purchase")
    assert "Re-registering" in caplog.text


def _slow_bee(result, delay=0.2):
    """Bee answers only after the gateway's deadline, as a slow chain does."""
    async def buy(**kw):
        await asyncio.sleep(delay)
        if isinstance(result, Exception):
            raise result
        return result
    return buy


def test_slow_bee_is_awaited_not_cut_off(env, monkeypatch):
    """Bee's request stays open past our deadline, so the batch keeps its label
    and Bee's own answer delivers it: no lookup at all."""
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    buy.side_effect = _slow_bee(BATCH)
    first, retry = _run_pending(app, None, key="k-slow")
    assert first.status_code == 202
    assert buy.await_args.kwargs["timeout"] == settings.STAMP_PURCHASE_BEE_TIMEOUT_SECONDS
    assert stamp_ownership_manager.get_stamp_info(BATCH)["owner"] == PAYER
    assert retry.status_code == 201 and retry.json()["batchID"] == BATCH
    find.assert_not_called()
    assert fac.settle.await_count == 1


def test_slow_bee_refusal_is_recorded_as_such(env, monkeypatch):
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    req = httpx2.Request("POST", "http://bee/stamps/1/17")
    buy.side_effect = _slow_bee(httpx2.HTTPStatusError(
        "x", request=req, response=httpx2.Response(400, json={"message": "insufficient funds"}, request=req)))
    first, retry = _run_pending(app, None, key="k-refused")
    assert first.status_code == 202
    assert "refused by Bee" in _audit("payment_failed")[0]["data"]["reason"]
    assert retry.json()["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    find.assert_not_called()


@pytest.mark.parametrize("bee_response", [
    {"text": ""},
    {"json": {"message": "dial tcp 10.0.0.1:1633: connect: refused (bee.internal)"}},
])
def test_slow_bee_refusal_hides_the_bee_address(env, monkeypatch, bee_response):
    """A refusal after payment: neither the refund reason in the audit log nor
    any response names the internal Bee address (#549)."""
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    req = httpx2.Request("POST", "http://bee.internal:1633/stamps/1/17")
    buy.side_effect = _slow_bee(httpx2.HTTPStatusError(
        "Client error '400 Bad Request' for url 'http://bee.internal:1633/stamps/1/17'",
        request=req, response=httpx2.Response(400, request=req, **bee_response)))
    first, retry = _run_pending(app, None, key="k-refused-hidden")
    reason = _audit("payment_failed")[0]["data"]["reason"]
    assert "refused by Bee" in reason
    for shown in (reason, first.text, retry.text):
        for secret in ("bee.internal", "10.0.0.1", "1633"):
            assert secret not in shown, shown


def test_slow_bee_connection_lost_falls_back_to_the_label(env, monkeypatch):
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    buy.side_effect = _slow_bee(httpx2.RemoteProtocolError("bee restarted"))
    first, retry = _run_pending(app, None, key="k-lost")
    assert first.status_code == 202
    assert find.await_count == 1
    assert retry.status_code == 201 and retry.json()["batchID"] == BATCH


def test_taken_batch_is_recorded_as_taken(env):
    app, fac, buy, find = env
    stamp_ownership_manager._registry[BATCH] = {"owner": "0x" + "d4" * 20, "mode": "paid"}
    first, _ = _run_pending(app, None, key="k-taken")
    assert first.status_code == 202
    assert "already registered" in _audit("payment_failed")[0]["data"]["reason"]


def test_paid_purchases_waiting_on_bee_are_capped_before_payment(env, monkeypatch):
    from app.api.endpoints import stamps
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "STAMP_MAX_CONCURRENT_PAID_PURCHASES", 1)
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    gate = asyncio.Event()

    async def slow(**kw):
        await gate.wait()
        return BATCH
    buy.side_effect = slow

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            first = await c.post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
            second = await c.post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
            gate.set()
            for _ in range(200):
                if not stamps._PENDING_TASKS:
                    break
                await asyncio.sleep(0.01)
            return first, second
    first, second = asyncio.run(run())
    assert first.status_code == 202
    assert second.status_code == 503 and second.json()["detail"]["code"] == "PURCHASE_CAPACITY"
    assert fac.settle.await_count == 1          # the refused one was not charged
    assert stamps._paid_purchases_in_flight == 0


def test_shutdown_waits_then_records_a_purchase_still_at_bee(env, monkeypatch):
    from app.api.endpoints import stamps
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)

    async def hung(**kw):
        await asyncio.sleep(3600)
    buy.side_effect = hung

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
            await stamps.drain_pending_purchases(0.05)
            return r
    assert asyncio.run(run()).status_code == 202
    reason = _audit("payment_failed")[0]["data"]["reason"]
    assert "in flight at shutdown" in reason and "paid-" in reason
    assert not stamps._PENDING_TASKS


def test_shutdown_lets_a_purchase_finish_within_the_grace(env, monkeypatch):
    from app.api.endpoints import stamps
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    buy.side_effect = _slow_bee(BATCH, delay=0.2)

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            await c.post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
            await stamps.drain_pending_purchases(5)
    asyncio.run(run())
    assert stamp_ownership_manager.get_stamp_info(BATCH)["owner"] == PAYER


def test_pending_setup_failure_is_still_recorded(env, monkeypatch):
    from app.api.endpoints import stamps
    app, fac, buy, find = env
    find.return_value = None

    def broken(*a, **kw):
        raise TypeError("cannot start")
    monkeypatch.setattr(stamps, "_finish_pending_purchase", broken)
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 202
    assert "not followed up" in _audit("payment_failed")[0]["data"]["reason"]


def test_late_result_reaches_a_key_whose_request_ended_before_the_202(tmp_path):
    """Client gone before the 202: the key's entry is still 'settled'. The late
    201 must finalise it, not leave SETTLED_PENDING (ask for a refund)."""
    from app.x402.idempotency import IdempotencyStore
    s = IdempotencyStore(state_file=str(tmp_path / "idem.json"))
    _, _, token = s.begin("e", "h", "a1")
    # A real 32-byte hash: only a valid one is echoed in a header (#607).
    s.mark_settled("e", token, "a1", "0x" + "7e" * 32)
    s.abandon("e", token)                      # the request ended without a response
    s.resolve("e", token, 201, b'{"batchID": "b"}')
    state, entry, _ = s.begin("e", "h", "a2")
    assert state == "done" and entry["status"] == 201
    assert entry["headers"]["x-payment-transaction"] == "0x" + "7e" * 32


# --- with the spend reservation (#408) --------------------------------------

def _gateway_spent():
    from app.api.endpoints import stamps
    return stamps.spend_budget_tracker.snapshot()["gateway_spent"]


def test_pending_paid_purchase_keeps_its_spend_hold(env):
    """A 202 is not a refusal: the batch may still be bought, so the BZZ stays reserved."""
    app, fac, buy, find = env
    find.return_value = None
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 202
    assert _gateway_spent() > 0


def test_refused_paid_purchase_releases_its_spend_hold(env):
    """Bee's own 4xx answer: nothing was bought, so nothing stays reserved."""
    app, fac, buy, find = env
    req = httpx2.Request("POST", "http://bee/stamps/1/17")
    buy.side_effect = httpx2.HTTPStatusError("x", request=req, response=httpx2.Response(400, request=req))
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 400
    find.assert_not_called()
    assert _gateway_spent() == 0


def test_capacity_refusal_releases_its_spend_hold(env, monkeypatch):
    from app.api.endpoints import stamps
    app, fac, buy, find = env
    monkeypatch.setattr(stamps, "_paid_purchases_in_flight", 1)
    monkeypatch.setattr(settings, "STAMP_MAX_CONCURRENT_PAID_PURCHASES", 1)
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 503
    assert fac.settle.await_count == 0
    assert _gateway_spent() == 0


# --- after the 202: spend metric, hold and expiry (#468) ---------------------

def _spend_recorded():
    from prometheus_client import REGISTRY
    return sum(REGISTRY.get_sample_value("gateway_stamp_spend_bzz_total",
                                         {"operation": "stamp purchase", "charged": c}) or 0.0
               for c in ("budget", "paid"))


def test_late_delivery_is_counted_as_spent(env, monkeypatch):
    """Delivered after the 202: the BZZ is in gateway_stamp_spend_bzz_total, as
    for a purchase Bee answered in time."""
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    buy.side_effect = _slow_bee(BATCH)
    before = _spend_recorded()
    first, retry = _run_pending(app, None, key="k-late-spend")
    assert first.status_code == 202
    assert retry.status_code == 201
    assert _spend_recorded() - before == pytest.approx(_gateway_spent())
    assert _gateway_spent() > 0


def test_late_delivery_found_by_label_is_counted_as_spent(env):
    """The other late path: Bee gave no answer, the background lookup found it."""
    app, fac, buy, find = env
    find.side_effect = [None, BATCH]
    before = _spend_recorded()
    first, retry = _run_pending(app, None, key="k-late-lookup-spend")
    assert first.status_code == 202 and retry.status_code == 201
    assert _spend_recorded() - before == pytest.approx(_gateway_spent())


def test_background_bee_4xx_releases_the_hold(env, monkeypatch):
    """Bee refused the purchase after the 202: nothing was spent, so the hold
    goes back now instead of at midnight, and nothing is counted as spent."""
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    req = httpx2.Request("POST", "http://bee/stamps/1/17")
    buy.side_effect = _slow_bee(httpx2.HTTPStatusError(
        "x", request=req, response=httpx2.Response(400, json={"message": "insufficient funds"}, request=req)))
    before = _spend_recorded()
    first, retry = _run_pending(app, None, key="k-refused-hold")
    assert first.status_code == 202
    assert retry.json()["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    assert _gateway_spent() == 0
    assert _spend_recorded() == before


def test_background_bee_5xx_keeps_the_hold(env, monkeypatch):
    """A 5xx may have spent: the hold stays and is counted as uncertain."""
    from prometheus_client import REGISTRY
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    req = httpx2.Request("POST", "http://bee/stamps/1/17")
    buy.side_effect = _slow_bee(httpx2.HTTPStatusError(
        "x", request=req, response=httpx2.Response(500, request=req)))
    uncertain = lambda: REGISTRY.get_sample_value(
        "gateway_spend_uncertain_bzz_total", {"operation": "stamp purchase"}) or 0.0
    before = uncertain()
    first, _ = _run_pending(app, None, key="k-5xx-hold")
    assert first.status_code == 202
    assert _gateway_spent() > 0
    assert uncertain() - before == pytest.approx(_gateway_spent())


def _freeze_swarm_api_clock(monkeypatch, at):
    """Make every datetime.now() that swarm_api reads return `at` (#658).

    Only swarm_api's own `datetime` name is replaced, by a copy of the real
    module whose datetime class has a fixed now(); everything else in the
    module is the real one.
    """
    real = swarm_api.datetime

    class Frozen(real.datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz) if tz is not None else at.replace(tzinfo=None)

    clock = types.ModuleType(real.__name__)
    clock.__dict__.update(vars(real))
    clock.datetime = Frozen
    monkeypatch.setattr(swarm_api, "datetime", clock)


def test_late_201_carries_expires_at(env, monkeypatch):
    """The 201 a keyed retry gets after a late delivery has expires_at, as the 201
    answered in time does: estimated from the amount at today's price.

    The gateway and the test each compute the expiry from the current time, so
    the clock is frozen: otherwise the two differ when a second boundary falls
    between them (#658). The instant is just before a boundary on purpose.
    """
    app, fac, buy, find = env
    _freeze_swarm_api_clock(monkeypatch, swarm_api.datetime.datetime(
        2026, 11, 6, 12, 0, 41, 999999, tzinfo=swarm_api.datetime.timezone.utc))
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    buy.side_effect = _slow_bee(BATCH)
    first, retry = _run_pending(app, None, key="k-late-expiry")
    assert first.status_code == 202 and retry.status_code == 201
    amount = int(first.json()["amount"])
    assert retry.json()["expires_at"] == swarm_api.expiry_from_amount(amount, 24000)
    assert retry.json()["expires_at"] is not None
    assert retry.json()["expires_at"].startswith("2026-11-07T")     # read the frozen clock


# --- round 2: every pending outcome settles the hold once (#468) ----------------

def _uncertain():
    from prometheus_client import REGISTRY
    return REGISTRY.get_sample_value("gateway_spend_uncertain_bzz_total", {"operation": "stamp purchase"}) or 0.0


def test_timeout_then_not_found_counts_the_hold_as_uncertain(env):
    """Bee timed out after the payment and the background lookup found nothing:
    the hold stays and is counted as uncertain, once."""
    app, fac, buy, find = env
    find.return_value = None
    before, spent_before = _uncertain(), _spend_recorded()
    first, retry = _run_pending(app, None, key="k-not-found-uncertain")
    assert first.status_code == 202
    assert retry.json()["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    assert _gateway_spent() > 0
    assert _uncertain() - before == pytest.approx(_gateway_spent())
    assert _spend_recorded() == spent_before


def test_batch_taken_by_someone_else_counts_the_hold_as_uncertain(env):
    app, fac, buy, find = env
    stamp_ownership_manager._registry[BATCH] = {"owner": "0x" + "d4" * 20, "mode": "paid"}
    before = _uncertain()
    first, _ = _run_pending(app, None, key="k-taken-uncertain")
    assert first.status_code == 202
    assert _uncertain() - before == pytest.approx(_gateway_spent())
    assert _gateway_spent() > 0


def test_lookup_error_in_the_background_counts_the_hold_as_uncertain(env):
    app, fac, buy, find = env
    find.side_effect = [None, RuntimeError("node gone")]
    before = _uncertain()
    first, _ = _run_pending(app, None, key="k-lookup-error-uncertain")
    assert first.status_code == 202
    assert _uncertain() - before == pytest.approx(_gateway_spent())


def _cancelled_request_then_background(app, key):
    """A paid request cut off while Bee works; its background half finishes."""
    from app.api.endpoints import stamps

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            h = {"X-PAYMENT": pay(), "Idempotency-Key": key}
            req = asyncio.ensure_future(c.post("/api/v1/stamps/", json=BODY, headers=h))
            for _ in range(200):           # until Bee's request is running
                if stamps._PENDING_TASKS:
                    break
                await asyncio.sleep(0.005)
            req.cancel()
            await asyncio.gather(req, return_exceptions=True)
            for _ in range(400):
                if not stamps._PENDING_TASKS:
                    break
                await asyncio.sleep(0.01)
            assert not stamps._PENDING_TASKS
    asyncio.run(run())


def test_cancelled_request_then_delivered_is_counted_once_as_spent(env, monkeypatch):
    """The request is cut off after the hand-off: only the background half
    settles the hold, so the cost is spent, never also uncertain."""
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 30)
    buy.side_effect = _slow_bee(BATCH, delay=0.1)
    before, spent_before = _uncertain(), _spend_recorded()
    _cancelled_request_then_background(app, "k-cancel-delivered")
    assert stamp_ownership_manager.get_stamp_info(BATCH)["owner"] == PAYER
    assert _spend_recorded() - spent_before == pytest.approx(_gateway_spent())
    assert _uncertain() == before


def test_cancelled_request_then_bee_4xx_releases_without_counting(env, monkeypatch):
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 30)
    req = httpx2.Request("POST", "http://bee/stamps/1/17")
    buy.side_effect = _slow_bee(httpx2.HTTPStatusError(
        "x", request=req, response=httpx2.Response(400, request=req)), delay=0.1)
    before = _uncertain()
    _cancelled_request_then_background(app, "k-cancel-4xx")
    assert _gateway_spent() == 0
    assert _uncertain() == before


def test_shutdown_during_the_late_expiry_read_still_stores_the_201(env, monkeypatch):
    """A cancel while the late 201's price is read must not leave the 202 for
    the Idempotency-Key: the 201 is stored, without expires_at."""
    from app.api.endpoints import stamps
    app, fac, buy, find = env
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    buy.side_effect = _slow_bee(BATCH)

    async def chainstate():
        # Only the background half reads the price after the batch is
        # registered: that is the read to hang.
        if stamp_ownership_manager.get_stamp_info(BATCH):
            await asyncio.sleep(3600)
        return {"currentPrice": "24000", "minimumValidityBlocks": 17280, "block": 180000}

    async def run():
        with patch("app.services.swarm_api.get_chainstate", new=chainstate):
            async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
                h = lambda: {"X-PAYMENT": pay(), "Idempotency-Key": "k-late-cancel"}
                first = await c.post("/api/v1/stamps/", json=BODY, headers=h())
                for _ in range(200):       # until the batch is registered
                    if stamp_ownership_manager.get_stamp_info(BATCH):
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.05)  # now waiting on the price read
                for t in list(stamps._PENDING_TASKS):
                    t.cancel()
                await asyncio.gather(*list(stamps._PENDING_TASKS), return_exceptions=True)
                retry = await c.post("/api/v1/stamps/", json=BODY, headers=h())
                return first, retry
    first, retry = asyncio.run(run())
    assert first.status_code == 202
    assert retry.status_code == 201, retry.text
    assert retry.json()["batchID"] == BATCH and retry.json()["expires_at"] is None


# --- round 3: the cancellation paths keep the hold and count it once (#468) -------

def test_background_cancelled_at_shutdown_counts_the_hold_once(env):
    """The background search is cancelled at shutdown: the hold stays and is
    counted as uncertain exactly once, by the background half."""
    from app.api.endpoints import stamps
    app, fac, buy, find = env
    calls = []

    async def lookup(*a, **kw):
        calls.append(1)
        if len(calls) > 1:              # the background search: still looking at shutdown
            await asyncio.sleep(3600)
        return None
    find.side_effect = lookup
    before, spent_before = _uncertain(), _spend_recorded()

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
            for _ in range(200):
                if len(calls) > 1:
                    break
                await asyncio.sleep(0.01)
            assert len(calls) > 1, "the background search is running"
            await stamps.drain_pending_purchases(0)
            return r
    assert asyncio.run(run()).status_code == 202
    assert "interrupted" in _audit("payment_failed")[0]["data"]["reason"]
    assert _gateway_spent() > 0                                   # the hold is kept
    assert _uncertain() - before == pytest.approx(_gateway_spent())   # counted once
    assert _spend_recorded() == spent_before


def _cancel_request_while(app, started):
    """Start a paid request, cancel it once `started()` is true, and return
    whether a background half was left running."""
    from app.api.endpoints import stamps

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as c:
            req = asyncio.ensure_future(c.post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()}))
            for _ in range(400):
                if started():
                    break
                await asyncio.sleep(0.005)
            assert started(), "the request reached the point to cancel at"
            req.cancel()
            await asyncio.gather(req, return_exceptions=True)
            await asyncio.sleep(0.05)    # anything left behind would run now
            return bool(stamps._PENDING_TASKS)
    return asyncio.run(run())


def test_request_cancelled_during_the_in_handler_lookup_counts_the_hold_once(env):
    """Cancelled before any hand-off, while the handler itself looks for the
    batch: the handler keeps the hold and counts it once; nothing else does."""
    app, fac, buy, find = env
    looking = []

    async def lookup(*a, **kw):
        looking.append(1)
        await asyncio.sleep(3600)
    find.side_effect = lookup
    before, spent_before = _uncertain(), _spend_recorded()
    left_running = _cancel_request_while(app, lambda: bool(looking))
    assert not left_running                                      # nothing handed off
    assert len(looking) == 1
    assert _gateway_spent() > 0                                   # the hold is kept
    assert _uncertain() - before == pytest.approx(_gateway_spent())   # counted once
    assert _spend_recorded() == spent_before


def test_request_cancelled_during_settlement_counts_the_hold_once(env):
    """Cancelled while the payment is settling: the outcome is unknown, so the
    hold is kept and counted once, in the handler."""
    app, fac, buy, find = env
    settling = []

    async def settle(*a, **kw):
        settling.append(1)
        await asyncio.sleep(3600)
    fac.settle.side_effect = settle
    before, spent_before = _uncertain(), _spend_recorded()
    left_running = _cancel_request_while(app, lambda: bool(settling))
    assert not left_running
    buy.assert_not_called()
    assert _gateway_spent() > 0
    assert _uncertain() - before == pytest.approx(_gateway_spent())
    assert _spend_recorded() == spent_before


# --- Bee 2.8.4+ answers 504 with its createBatch transaction (#815) ---------
#
# From v2.8.4 Bee waits at most 120 s for the receipt, then answers
# 504 {"code": 504, "message": ..., "txHash": ...}. A batch mined after that is
# stored with the label "recovered". The batch ID is derived from the
# transaction's calldata: keccak256(abi.encode(sender, nonce)).

_REAL_FIND = swarm_api.find_purchased_batch
BEE_WALLET = "0x" + "5a" * 20
TX = "0x" + "7b" * 32


def _create_batch_calldata(amount, depth, nonce, owner=BEE_WALLET, selector_of=None):
    from eth_abi import encode as abi_encode
    from eth_utils import keccak, to_checksum_address
    signature = selector_of or b"createBatch(address,uint256,uint8,uint8,bytes32,bool)"
    args = abi_encode(["address", "uint256", "uint8", "uint8", "bytes32", "bool"],
                      [to_checksum_address(owner), int(amount), depth, 16, nonce, False])
    return "0x" + (keccak(signature)[:4] + args).hex()


def _derived_id(nonce, owner=BEE_WALLET):
    from app.services.gnosis_chain import compute_batch_id
    return compute_batch_id(owner, nonce)[2:]


def _bee_504(body=None, text=None, status_code=504):
    req = httpx2.Request("POST", "http://bee/stamps/1/17")
    if body is not None:
        resp = httpx2.Response(status_code, json=body, request=req)
    else:
        resp = httpx2.Response(status_code, text=text or "", request=req)
    return httpx2.HTTPStatusError("x", request=req, response=resp)


def _receipt_timeout_body(tx=TX):
    return {"code": 504, "message": "transaction was not mined before the wait timed out; "
                                    "it may still be pending", "txHash": tx}


def _transactions_bee(transactions, calls=None):
    """A Bee that serves GET /transactions/{hash} from `transactions` (hash -> response)."""
    def handler(request):
        if calls is not None:
            calls.append(request.url.path)
        tx = request.url.path.rsplit("/", 1)[-1]
        answer = transactions.get(tx)
        if answer is None:
            return httpx2.Response(404, json={"code": 404, "message": "unknown transaction"})
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx2.Response):
            return answer
        return httpx2.Response(200, json={"transactionHash": tx, "data": answer,
                                          "description": "Postage batch creation"})
    return _bee(handler)


def _derive(err, transactions, depth=17, amount=1000):
    with patch("app.services.swarm_api.get_client", return_value=_transactions_bee(transactions)):
        return asyncio.run(swarm_api.batch_id_from_receipt_timeout(err, depth, amount, interval=0))


def test_receipt_timeout_gives_the_batch_id_of_bees_create_batch():
    nonce = secrets.token_bytes(32)
    got = _derive(_bee_504(_receipt_timeout_body()), {TX: _create_batch_calldata(1000, 17, nonce)})
    assert got.tx_hash == TX
    assert got.batch_id == _derived_id(nonce)
    # Bee's /stamps format: lower-case hex, no 0x.
    assert len(got.batch_id) == 64 and got.batch_id == got.batch_id.lower()


@pytest.mark.parametrize("err", [
    _bee_504(text=""),                                            # no body (a proxy's 504)
    _bee_504(text="<html>504 Gateway Time-out</html>"),           # not JSON
    _bee_504(["not", "a", "dict"]),
    _bee_504({"code": 504, "message": "approval was not mined before the wait timed out"}),  # no txHash
    _bee_504({"code": 504, "message": "m", "txHash": "0x1234"}),  # malformed
    _bee_504({"code": 504, "message": "m", "txHash": "7b" * 32}),  # no 0x
    _bee_504({"code": 504, "message": "m", "txHash": 12345}),
    _bee_504(_receipt_timeout_body(), status_code=502),           # not a 504
    httpx2.ReadTimeout("slow"),
    RuntimeError("anything else"),
], ids=["empty", "html", "list", "no-txhash", "short", "no-0x", "int", "502", "timeout", "other"])
def test_receipt_timeout_without_a_usable_tx_hash_gives_none(err):
    nonce = secrets.token_bytes(32)
    calls = []
    with patch("app.services.swarm_api.get_client",
               return_value=_transactions_bee({TX: _create_batch_calldata(1000, 17, nonce)}, calls)):
        got = asyncio.run(swarm_api.batch_id_from_receipt_timeout(err, 17, 1000, interval=0))
    assert got is None
    assert calls == []      # not even asked: nothing to look up


@pytest.mark.parametrize("answer", [
    None,                                                         # Bee: unknown transaction (404)
    httpx2.Response(500, json={"message": "cannot get transaction"}),
    httpx2.ConnectError("down"),
    httpx2.Response(200, text="not json"),
    httpx2.Response(200, json={"transactionHash": TX}),           # no data
    "0x",                                                         # empty calldata
    "0xzz",                                                       # not hex
    "0x" + "00" * 40,                                             # truncated
], ids=["404", "500", "connect", "not-json", "no-data", "empty", "not-hex", "truncated"])
def test_receipt_timeout_with_an_unreadable_transaction_gives_none(answer):
    transactions = {} if answer is None else {TX: answer}
    assert _derive(_bee_504(_receipt_timeout_body()), transactions) is None


def test_receipt_timeout_of_another_transaction_gives_none():
    """Bee sends expireLimited before createBatch; its timeout also carries a hash."""
    nonce = secrets.token_bytes(32)
    data = _create_batch_calldata(1000, 17, nonce, selector_of=b"expireLimited(uint256)")
    assert _derive(_bee_504(_receipt_timeout_body()), {TX: data}) is None


@pytest.mark.parametrize("amount,depth", [(999, 17), (1000, 18)])
def test_receipt_timeout_of_a_create_batch_for_another_purchase_gives_none(amount, depth):
    nonce = secrets.token_bytes(32)
    data = _create_batch_calldata(amount, depth, nonce)
    assert _derive(_bee_504(_receipt_timeout_body()), {TX: data}) is None


def test_receipt_timeout_unknown_transaction_is_asked_once():
    """Bee's 404 (unknown transaction) is final: no retries."""
    calls = []
    with patch("app.services.swarm_api.get_client", return_value=_transactions_bee({}, calls)):
        got = asyncio.run(swarm_api.batch_id_from_receipt_timeout(
            _bee_504(_receipt_timeout_body()), 17, 1000, attempts=3, interval=0))
    assert got is None
    assert calls == [f"/transactions/{TX}"]


def test_receipt_timeout_retries_a_failed_transaction_read():
    nonce = secrets.token_bytes(32)
    answers = [httpx2.Response(500), httpx2.Response(200, json={"data": _create_batch_calldata(1000, 17, nonce)})]
    client = _bee(lambda request: answers.pop(0))
    with patch("app.services.swarm_api.get_client", return_value=client):
        got = asyncio.run(swarm_api.batch_id_from_receipt_timeout(
            _bee_504(_receipt_timeout_body()), 17, 1000, interval=0))
    assert got.batch_id == _derived_id(nonce)


@pytest.mark.parametrize("stamps,known,expected", [
    # Bee lists the late batch as "recovered": matched by its exact ID.
    ([_stamp("ab" * 32, label="recovered", block=600)], set(), "ab" * 32),
    ([_stamp("AB" * 32, label="recovered", block=600)], set(), "AB" * 32),
    # Another purchase's recovered batch, same depth and amount: never matched.
    ([_stamp("cd" * 32, label="recovered", block=600)], set(), None),
    ([_stamp("cd" * 32, label="recovered", block=600),
      _stamp("ab" * 32, label="recovered", block=601)], set(), "ab" * 32),
    # The exact ID still needs the other conditions.
    ([_stamp("ab" * 32, label="recovered", block=600)], {"ab" * 32}, None),
    ([_stamp("ab" * 32, label="recovered", block=499)], set(), None),
    ([_stamp("ab" * 32, label="recovered", depth=18, block=600)], set(), None),
    ([_stamp("ab" * 32, label="recovered", amount="999", block=600)], set(), None),
    # The label still matches as before.
    ([_stamp("ef" * 32, block=600)], set(), "ef" * 32),
])
def test_find_purchased_batch_by_the_derived_id(stamps, known, expected):
    with patch("app.services.swarm_api.get_local_stamps", new=AsyncMock(return_value=stamps)):
        got = asyncio.run(swarm_api.find_purchased_batch("lbl", 17, 1000, known.__contains__, 500, 0,
                                                         batch_id="ab" * 32))
    assert got == expected


# --- the gateway, end to end, with Bee answering 504 ------------------------

OTHER_PAYER = "0x" + "d4" * 20


class _Bee504:
    """Bee answers POST /stamps with 504 + txHash; its createBatch is mined
    later and listed as "recovered" once `mined` is set."""

    def __init__(self, delay=0.0, body="receipt-timeout", data_of=None):
        self.nonce = secrets.token_bytes(32)
        self.delay = delay
        self.body = body
        self.data_of = data_of
        self.sent = {}
        self.mined = True
        self.extra_stamps = []

    @property
    def batch_id(self):
        return _derived_id(self.nonce)

    async def buy(self, **kw):
        self.sent = kw
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.body == "receipt-timeout":
            raise _bee_504(_receipt_timeout_body())
        if self.body is None:
            raise _bee_504(text="")
        raise _bee_504(self.body)

    def client(self):
        def data():
            if self.data_of:
                return self.data_of(self)
            return _create_batch_calldata(self.sent["amount"], self.sent["depth"], self.nonce)
        return _bee(lambda request: httpx2.Response(200, json={"transactionHash": TX, "data": data()}))

    async def stamps(self):
        listed = list(self.extra_stamps)
        if self.mined:
            listed.append({"batchID": self.batch_id, "label": "recovered", "depth": self.sent["depth"],
                           "amount": str(self.sent["amount"]), "blockNumber": 180005})
        return listed


@pytest.fixture
def bee504(env, monkeypatch):
    app, fac, buy, find = env
    bee = _Bee504()
    monkeypatch.setattr(settings, "STAMP_PURCHASE_LOOKUP_SECONDS", 0)
    monkeypatch.setattr(settings, "STAMP_PURCHASE_BACKGROUND_LOOKUP_SECONDS", 0)
    buy.side_effect = bee.buy
    find.side_effect = _REAL_FIND
    with patch("app.services.swarm_api.get_client", side_effect=lambda: bee.client()), \
         patch("app.services.swarm_api.get_local_stamps", side_effect=bee.stamps):
        yield app, fac, bee, find


def test_request_half_registers_the_recovered_batch_of_bees_transaction(bee504):
    app, fac, bee, find = bee504
    r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 201 and r.json()["batchID"] == bee.batch_id
    assert stamp_ownership_manager.get_stamp_info(bee.batch_id)["owner"] == PAYER
    assert find.await_args.kwargs["batch_id"] == bee.batch_id
    assert fac.settle.await_count == 1


def test_background_half_delivers_the_recovered_batch_late(bee504, monkeypatch):
    """Usual case: our deadline passes first (202), then Bee's 504 reaches the background half."""
    app, fac, bee, find = bee504
    monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
    bee.delay = 0.2
    first, retry = _run_pending(app, None, key="k-504-late")
    assert first.status_code == 202
    assert stamp_ownership_manager.get_stamp_info(bee.batch_id)["owner"] == PAYER
    assert retry.status_code == 201 and retry.json()["batchID"] == bee.batch_id
    delivered = _audit("payment_delivered")[0]["data"]
    assert delivered["late"] is True and delivered["resource"]["batchID"] == bee.batch_id
    assert _spend_recorded() > 0


def test_request_half_not_found_hands_the_batch_id_to_the_background(bee504):
    """Not mined during the request's lookup, mined before the background one."""
    app, fac, bee, find = bee504
    polls = []

    async def stamps():
        polls.append(1)
        bee.mined = len(polls) > 1
        return await _Bee504.stamps(bee)

    with patch("app.services.swarm_api.get_local_stamps", side_effect=stamps):
        first, retry = _run_pending(app, None, key="k-504-handover")
    assert first.status_code == 202
    pending = _audit("purchase_pending")[0]["data"]
    assert pending["bee_transaction"] == TX and pending["expected_batch_id"] == bee.batch_id
    assert stamp_ownership_manager.get_stamp_info(bee.batch_id)["owner"] == PAYER
    assert retry.status_code == 201 and retry.json()["batchID"] == bee.batch_id


@pytest.mark.parametrize("late", [False, True], ids=["request-half", "background-half"])
def test_not_mined_records_the_transaction_and_expected_batch(bee504, monkeypatch, late):
    app, fac, bee, find = bee504
    if late:
        monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
        bee.delay = 0.2
    bee.mined = False
    first, retry = _run_pending(app, None, key=f"k-504-never-{late}")
    assert first.status_code == 202
    reason = _audit("payment_failed")[0]["data"]["reason"]
    assert "after settlement: not found" in reason
    assert TX in reason and bee.batch_id in reason
    assert retry.json()["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    assert _uncertain() > 0


@pytest.mark.parametrize("late", [False, True], ids=["request-half", "background-half"])
def test_derived_batch_registered_to_someone_else_is_not_taken(bee504, monkeypatch, late):
    app, fac, bee, find = bee504
    if late:
        monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
        bee.delay = 0.2
    # Registered by the time the lookup runs, so the lookup itself skips it.
    stamp_ownership_manager._registry[bee.batch_id] = {"owner": OTHER_PAYER, "mode": "paid"}
    first, retry = _run_pending(app, None, key=f"k-504-taken-{late}")
    assert first.status_code == 202
    assert stamp_ownership_manager.get_stamp_info(bee.batch_id)["owner"] == OTHER_PAYER
    assert retry.json()["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    # Not "not mined in time": the batch exists, so it is not one to assign by hand.
    reason = _audit("payment_failed")[0]["data"]["reason"]
    assert f"found ({bee.batch_id}) but already registered to someone else" in reason
    assert TX in reason
    assert "not found" not in reason and "not mined" not in reason


@pytest.mark.parametrize("late", [False, True], ids=["request-half", "background-half"])
def test_a_concurrent_purchases_recovered_batch_is_never_attributed(bee504, monkeypatch, late):
    """Same depth and amount, also 'recovered', also after the start block: not this purchase's."""
    app, fac, bee, find = bee504
    if late:
        monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
        bee.delay = 0.2
    bee.mined = False
    other = _derived_id(secrets.token_bytes(32))

    async def stamps():
        return [{"batchID": other, "label": "recovered", "depth": bee.sent["depth"],
                 "amount": str(bee.sent["amount"]), "blockNumber": 180005}]

    with patch("app.services.swarm_api.get_local_stamps", side_effect=stamps):
        first, retry = _run_pending(app, None, key=f"k-504-other-{late}")
    assert first.status_code == 202
    assert stamp_ownership_manager.get_stamp_info(other) is None
    assert retry.json()["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"


@pytest.mark.parametrize("late", [False, True], ids=["request-half", "background-half"])
@pytest.mark.parametrize("body", [None, {"code": 504, "message": "m"}, {"code": 504, "message": "m", "txHash": "0x12"}],
                         ids=["no-body", "no-txhash", "malformed"])
def test_unusable_504_body_keeps_the_label_lookup(bee504, monkeypatch, late, body):
    """No usable txHash (a proxy's 504, or Bee 2.8.1 behind one): only the label is looked for,
    so the recovered batch is not attributed, exactly as before."""
    app, fac, bee, find = bee504
    if late:
        monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
        bee.delay = 0.2
    bee.body = body
    first, retry = _run_pending(app, None, key=f"k-504-body-{late}-{body}")
    assert first.status_code == 202
    assert all(c.kwargs.get("batch_id") is None for c in find.await_args_list)
    assert stamp_ownership_manager.get_stamp_info(bee.batch_id) is None
    reason = _audit("payment_failed")[0]["data"]["reason"]
    assert reason.startswith("stamp purchase after settlement: not found;") and TX not in reason


@pytest.mark.parametrize("late", [False, True], ids=["request-half", "background-half"])
def test_504_for_a_transaction_that_is_not_this_create_batch_keeps_the_label_lookup(bee504, monkeypatch, late):
    app, fac, bee, find = bee504
    if late:
        monkeypatch.setattr(settings, "SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS", 0.05)
        bee.delay = 0.2
    bee.data_of = lambda b: _create_batch_calldata(b.sent["amount"] + 1, b.sent["depth"], b.nonce)
    first, retry = _run_pending(app, None, key=f"k-504-mismatch-{late}")
    assert first.status_code == 202
    assert stamp_ownership_manager.get_stamp_info(bee.batch_id) is None
    assert all(c.kwargs.get("batch_id") is None for c in find.await_args_list)


def test_a_labelled_batch_is_still_found_after_a_504(bee504):
    """Bee 2.8.1-style outcome: the label is set; the derived ID does not get in the way."""
    app, fac, bee, find = bee504
    bee.mined = False
    labelled = "12" * 32

    async def stamps():
        return [{"batchID": labelled, "label": bee.sent["label"], "depth": bee.sent["depth"],
                 "amount": str(bee.sent["amount"]), "blockNumber": 180005}]

    with patch("app.services.swarm_api.get_local_stamps", side_effect=stamps):
        r = TestClient(app).post("/api/v1/stamps/", json=BODY, headers={"X-PAYMENT": pay()})
    assert r.status_code == 201 and r.json()["batchID"] == labelled
