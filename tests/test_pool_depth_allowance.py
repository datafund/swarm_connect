"""Pool acquire: only preset depths, allowance charged for what is handed out,
and a paid acquire priced from the same parse it is served from (#351, #362).
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services.pool_allowance import PoolAllowanceTracker


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STAMP_POOL_ENABLED", True)
    monkeypatch.setattr(settings, "POOL_DEFAULT_DAILY_ALLOWANCE", 1)
    monkeypatch.setattr(settings, "POOL_DAILY_ALLOWANCES", "")
    tracker = PoolAllowanceTracker(state_file=str(tmp_path / "allow.json"))
    import app.api.endpoints.pool as pool_ep
    monkeypatch.setattr(pool_ep, "pool_allowance_tracker", tracker)
    inventory = {"available": [20]}  # depths currently in the pool
    handed = []

    def exact(depth):
        return SimpleNamespace(batch_id=f"{len(handed):064x}", depth=depth) if depth in inventory["available"] else None

    def any_size(min_depth=17):
        bigger = sorted(d for d in inventory["available"] if d >= min_depth)
        return SimpleNamespace(batch_id=f"{len(handed):064x}", depth=bigger[0]) if bigger else None

    def release(batch_id):
        d = next(d for d in inventory["available"])
        handed.append(d)
        return SimpleNamespace(batch_id=batch_id, depth=d)

    mgr = pool_ep.stamp_pool_manager
    with patch.object(mgr, "get_available_stamp", side_effect=exact), \
         patch.object(mgr, "get_available_stamp_any_size", side_effect=any_size), \
         patch.object(mgr, "reserve_stamp", return_value=True), \
         patch.object(mgr, "release_reserved_stamp", side_effect=release), \
         patch.object(mgr, "trigger_replenishment_if_needed", return_value=False), \
         patch.object(pool_ep.stamp_ownership_manager, "register_stamp"):
        yield SimpleNamespace(tracker=tracker, handed=handed, inventory=inventory)


@pytest.mark.parametrize("depth", [-5, 0, 1, 16, 18, 19, 21, 23, 32])
def test_depths_outside_the_pool_sizes_are_rejected(pool, depth):
    r = TestClient(app).post("/api/v1/pool/acquire", json={"depth": depth})
    assert r.status_code == 422
    assert pool.handed == []


def test_allowance_is_charged_for_the_size_handed_out(pool):
    client = TestClient(app)
    # Only a medium batch is available: a small request is served with it and
    # charged to the medium bucket.
    r = client.post("/api/v1/pool/acquire", json={"size": "small"})
    assert r.status_code == 200 and r.json()["fallback_used"] is True
    assert pool.tracker.snapshot()["used"] == {"(unlisted)|medium": 1}
    # The medium allowance (1) is spent, so the next small request, which could
    # only be served a medium batch, is told small is unavailable (not charged
    # to "small", and not blamed on a medium allowance it never asked for).
    r = client.post("/api/v1/pool/acquire", json={"size": "small"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "REQUESTED_SIZE_UNAVAILABLE"
    assert r.json()["detail"]["size"] == "small"
    # An explicit medium request is the one that hits the medium allowance.
    r = client.post("/api/v1/pool/acquire", json={"size": "medium"})
    assert r.status_code == 429 and r.json()["detail"]["size"] == "medium"


def test_paid_acquire_is_not_served_a_larger_batch(pool, monkeypatch):
    import app.api.endpoints.pool as pool_ep
    from app.api.endpoints.pool import AcquireStampRequest, acquire_stamp
    req = SimpleNamespace(headers={}, client=None,
                          state=SimpleNamespace(x402_mode="paid", x402_payer="0xp"))
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        asyncio.run(acquire_stamp(AcquireStampRequest(size="small"), req))
    assert exc.value.status_code == 409
    assert pool.handed == []


def test_pool_price_uses_the_same_parse_as_the_handler(monkeypatch):
    """A string depth is coerced by the model, so it must be priced as that depth."""
    from app.x402 import dependency

    async def quote(operation, duration_hours, depth):
        return {"price_usd": float(2 ** depth)}

    class Req:
        url = SimpleNamespace(path="/api/v1/pool/acquire")
        method = "POST"
        async def json(self):
            return {"depth": "22"}

    monkeypatch.setattr(dependency, "get_price_quote", quote)
    monkeypatch.setattr(settings, "X402_POOL_MARKUP_PERCENT", 0)
    price = asyncio.run(dependency._calculate_price_for_request(Req()))
    assert price["price_usd"] == float(2 ** 22)


# These call the handler directly with a hand-built request, so request.state
# says "paid" without carrying the payment payload the dependency would have put
# there. The handler settles immediately before handing over a batch (#398), and
# settle_payment then reached the real facilitator with payment=None — raising
# AttributeError, which it converts into a 502. Patching settlement keeps these
# tests about what they are named for: which acquires draw on the allowance.
def _no_settlement(monkeypatch):
    import app.api.endpoints.pool as pool_ep
    monkeypatch.setattr(pool_ep, "settle_payment", AsyncMock())


def test_paid_acquire_of_an_available_size_uses_no_allowance(pool, monkeypatch):
    from app.api.endpoints.pool import AcquireStampRequest, acquire_stamp
    monkeypatch.setattr(settings, "X402_NETWORK", "base")  # paid bypass honoured
    _no_settlement(monkeypatch)
    req = SimpleNamespace(headers={}, client=None,
                          state=SimpleNamespace(x402_mode="paid", x402_payer="0xp"))
    resp = asyncio.run(acquire_stamp(AcquireStampRequest(size="medium"), req))
    assert resp.depth == 20
    assert pool.tracker.snapshot()["used"] == {}


def test_refused_paid_acquire_uses_no_allowance(pool, monkeypatch):
    """An empty pool must refuse without charging the allowance.

    This was passing for the wrong reason: settle_payment was raising a 502
    before the pool was ever consulted, and `pytest.raises(HTTPException)` was
    satisfied by that. It now asserts the 409 it means, so a settlement failure
    can no longer stand in for the behaviour under test.
    """
    from app.api.endpoints.pool import AcquireStampRequest, acquire_stamp
    from fastapi import HTTPException
    _no_settlement(monkeypatch)
    req = SimpleNamespace(headers={}, client=None,
                          state=SimpleNamespace(x402_mode="paid", x402_payer="0xp"))
    with pytest.raises(HTTPException) as e:
        asyncio.run(acquire_stamp(AcquireStampRequest(size="small"), req))
    assert e.value.status_code == 409, e.value.detail
    assert pool.tracker.snapshot()["used"] == {}


def test_one_client_cannot_take_a_whole_origin_bucket(pool, monkeypatch):
    """#366: the per-address sub-limit inside an origin's allowance."""
    monkeypatch.setattr(settings, "POOL_DEFAULT_DAILY_ALLOWANCE", 10)
    monkeypatch.setattr(settings, "POOL_ALLOWANCE_PER_IP", 2)
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    pool.inventory["available"] = [17]
    client = TestClient(app, client=("127.0.0.1", 50000))   # a peer in TRUSTED_PROXY_CIDRS (#723)

    def take(ip):
        return client.post("/api/v1/pool/acquire", json={"size": "small"},
                           headers={"X-Forwarded-For": ip, "Origin": "https://partner.example"}).status_code

    assert [take("198.51.100.1") for _ in range(3)] == [200, 200, 429]
    assert take("198.51.100.2") == 200   # another client of the same origin still can


def test_exhausted_allowance_offers_payment_when_it_would_bypass(pool, monkeypatch):
    """#374: 402 with accepts, so x402 clients can pay instead of seeing a 429."""
    from unittest.mock import AsyncMock
    monkeypatch.setattr(settings, "X402_ENABLED", True)
    monkeypatch.setattr(settings, "X402_NETWORK", "base")   # mainnet: payment bypasses the allowance
    monkeypatch.setattr(settings, "X402_PAY_TO_ADDRESS", "0xc87688A40CE2ff1765BA54497c7471c892755488")
    pool.inventory["available"] = [17]
    pool.tracker.consume(None, "small")                       # allowance (1) already used
    with patch("app.x402.dependency._calculate_price_for_request",
               new=AsyncMock(return_value={"price_usd": 0.05, "description": "Pooled stamp"})):
        r = TestClient(app).post("/api/v1/pool/acquire", json={"size": "small"})
    assert r.status_code == 402
    body = r.json()["detail"]
    assert body["x402Version"] == 1 and body["accepts"][0]["maxAmountRequired"] == "50000"
    assert body["code"] == "DAILY_STAMP_ALLOWANCE_EXHAUSTED"


def test_exhausted_allowance_on_a_testnet_stays_429(pool, monkeypatch):
    monkeypatch.setattr(settings, "X402_ENABLED", True)
    monkeypatch.setattr(settings, "X402_NETWORK", "base-sepolia")
    monkeypatch.setattr(settings, "X402_ALLOW_TESTNET_PAID_BYPASS", False)
    pool.inventory["available"] = [17]
    pool.tracker.consume(None, "small")
    assert TestClient(app).post("/api/v1/pool/acquire", json={"size": "small"}).status_code == 429


def _mainnet_x402(monkeypatch):
    monkeypatch.setattr(settings, "X402_ENABLED", True)
    monkeypatch.setattr(settings, "X402_NETWORK", "base")
    monkeypatch.setattr(settings, "X402_PAY_TO_ADDRESS", "0xc87688A40CE2ff1765BA54497c7471c892755488")


def test_a_pricing_failure_still_answers_429(pool, monkeypatch):
    """The 402 needs a price; if pricing fails the caller still gets the 429, not a 500."""
    from unittest.mock import AsyncMock
    _mainnet_x402(monkeypatch)
    pool.inventory["available"] = [17]
    pool.tracker.consume(None, "small")
    with patch("app.x402.dependency._calculate_price_for_request",
               new=AsyncMock(side_effect=RuntimeError("price feed down"))):
        r = TestClient(app).post("/api/v1/pool/acquire", json={"size": "small"})
    assert r.status_code == 429
    assert r.json()["detail"]["code"] == "DAILY_STAMP_ALLOWANCE_EXHAUSTED"


def test_per_client_exhaustion_offers_payment_too(pool, monkeypatch):
    """Both kinds of exhaustion are bypassed by paying, so both answer 402."""
    from unittest.mock import AsyncMock
    _mainnet_x402(monkeypatch)
    monkeypatch.setattr(settings, "POOL_DEFAULT_DAILY_ALLOWANCE", 10)
    monkeypatch.setattr(settings, "POOL_ALLOWANCE_PER_IP", 1)
    pool.inventory["available"] = [17]
    client = TestClient(app)
    with patch("app.x402.dependency._calculate_price_for_request",
               new=AsyncMock(return_value={"price_usd": 0.05, "description": "Pooled stamp"})):
        assert client.post("/api/v1/pool/acquire", json={"size": "small"}).status_code == 200
        r = client.post("/api/v1/pool/acquire", json={"size": "small"})
    assert r.status_code == 402
    body = r.json()["detail"]
    assert body["code"] == "DAILY_STAMP_ALLOWANCE_PER_CLIENT_EXHAUSTED"
    assert body["alternative"]["header"] == "X-PAYMENT"


def test_per_client_exhaustion_on_a_fallback_reports_the_size_unavailable(pool, monkeypatch):
    monkeypatch.setattr(settings, "POOL_DEFAULT_DAILY_ALLOWANCE", 10)
    monkeypatch.setattr(settings, "POOL_ALLOWANCE_PER_IP", 1)
    pool.inventory["available"] = [20]           # only medium: a small request falls back
    client = TestClient(app)
    assert client.post("/api/v1/pool/acquire", json={"size": "small"}).status_code == 200
    r = client.post("/api/v1/pool/acquire", json={"size": "small"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "REQUESTED_SIZE_UNAVAILABLE"


def test_an_empty_pool_is_reported_before_a_spent_allowance(pool, monkeypatch):
    """No 402 for a size that is not in stock: paying would not help."""
    _mainnet_x402(monkeypatch)
    pool.inventory["available"] = []
    pool.tracker.consume(None, "small")
    r = TestClient(app).post("/api/v1/pool/acquire", json={"size": "small"})
    assert r.status_code == 409


def test_a_paid_acquire_leaves_the_per_client_counter_alone(pool, monkeypatch):
    monkeypatch.setattr(settings, "X402_NETWORK", "base")
    monkeypatch.setattr(settings, "POOL_ALLOWANCE_PER_IP", 1)
    _no_settlement(monkeypatch)   # a hand-built paid request carries no payment (#398)
    pool.inventory["available"] = [17]
    from app.api.endpoints.pool import acquire_stamp, AcquireStampRequest
    req = SimpleNamespace(headers={}, client=SimpleNamespace(host="198.51.100.7"),
                          state=SimpleNamespace(x402_mode="paid", x402_payer="0xp"))
    asyncio.run(acquire_stamp(AcquireStampRequest(size="small"), req))
    assert pool.tracker.snapshot()["used"] == {}


def test_no_per_client_keys_are_written_when_the_limit_is_off(pool, monkeypatch):
    monkeypatch.setattr(settings, "POOL_ALLOWANCE_PER_IP", -1)
    pool.inventory["available"] = [17]
    assert TestClient(app).post("/api/v1/pool/acquire", json={"size": "small"}).status_code == 200
    assert pool.tracker.snapshot()["used"] == {"(unlisted)|small": 1}


def test_per_client_limit_groups_an_ipv6_client_by_its_64(pool, monkeypatch):
    """Keyed like every per-caller limit (#367): a fresh address in the same /64 is the same client."""
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1)
    monkeypatch.setattr(settings, "POOL_DEFAULT_DAILY_ALLOWANCE", 10)
    monkeypatch.setattr(settings, "POOL_ALLOWANCE_PER_IP", 1)
    pool.inventory["available"] = [17]
    client = TestClient(app, client=("127.0.0.1", 50000))   # a peer in TRUSTED_PROXY_CIDRS (#723)
    first = client.post("/api/v1/pool/acquire", json={"size": "small"},
                        headers={"X-Forwarded-For": "2001:db8:1:2::a"})
    second = client.post("/api/v1/pool/acquire", json={"size": "small"},
                         headers={"X-Forwarded-For": "2001:db8:1:2::b"})
    other = client.post("/api/v1/pool/acquire", json={"size": "small"},
                        headers={"X-Forwarded-For": "2001:db8:1:3::a"})
    assert (first.status_code, second.status_code, other.status_code) == (200, 429, 200)


def _exhaust(pool, monkeypatch, kind):
    """Drive one acquire into the refusal of the given kind and return the response."""
    pool.inventory["available"] = [17]
    client = TestClient(app)
    if kind == "per_origin":
        pool.tracker.consume(None, "small")                   # allowance (1) already used
    else:
        monkeypatch.setattr(settings, "POOL_DEFAULT_DAILY_ALLOWANCE", 10)
        monkeypatch.setattr(settings, "POOL_ALLOWANCE_PER_IP", 1)
        assert client.post("/api/v1/pool/acquire", json={"size": "small"}).status_code == 200
    # Pricing fails, so an x402-enabled gateway also stays on the 429 path and
    # the only difference between the cases below is X402_ENABLED.
    with patch("app.x402.dependency._calculate_price_for_request",
               new=AsyncMock(side_effect=RuntimeError("price feed down"))):
        return client.post("/api/v1/pool/acquire", json={"size": "small"})


_CODES = {"per_origin": "DAILY_STAMP_ALLOWANCE_EXHAUSTED",
          "per_client": "DAILY_STAMP_ALLOWANCE_PER_CLIENT_EXHAUSTED"}


@pytest.mark.parametrize("kind", ["per_origin", "per_client"])
def test_exhausted_allowance_does_not_offer_payment_when_x402_is_off(pool, monkeypatch, kind):
    """#480: with x402 off the middleware passes X-PAYMENT through unchanged, so
    a caller who pays as told gets the same refusal again. Point at direct
    purchase instead, even on a mainnet network."""
    _mainnet_x402(monkeypatch)
    monkeypatch.setattr(settings, "X402_ENABLED", False)
    r = _exhaust(pool, monkeypatch, kind)
    assert r.status_code == 429, r.text
    d = r.json()["detail"]
    assert d["code"] == _CODES[kind]
    assert d["alternative"]["endpoint"] == "POST /api/v1/stamps/"
    assert "header" not in d["alternative"] and "payment" not in d["alternative"]
    assert "X-PAYMENT" not in d["message"] and "x402" not in d["message"]


@pytest.mark.parametrize("kind", ["per_origin", "per_client"])
def test_exhausted_allowance_offers_payment_when_x402_is_on(pool, monkeypatch, kind):
    """Control for #480: same setup with x402 on, and the paid route is offered."""
    _mainnet_x402(monkeypatch)
    r = _exhaust(pool, monkeypatch, kind)
    assert r.status_code == 429, r.text
    d = r.json()["detail"]
    assert d["code"] == _CODES[kind]
    assert d["alternative"]["endpoint"] == "POST /api/v1/pool/acquire"
    assert d["alternative"]["header"] == "X-PAYMENT"
    assert "X-PAYMENT" in d["message"]
