"""The authorization's validity window, checked by the gateway itself (#646).

The facilitator checks validAfter and validBefore at verify. On a paid route
that settles after its work (the middleware fallback), an authorization that
was valid at verify but expired before settle would get its work done and its
settlement refused. So require_x402_payment refuses, before any work:

- an authorization with less than AUTHORIZATION_MIN_REMAINING_SECONDS (120)
  left before its validBefore: 402 PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON;
- one that is not valid yet (validAfter >= now): 402
  PAYMENT_AUTHORIZATION_NOT_YET_VALID.

Both with fresh `accepts`, in both x402 versions, on both settle paths. The
clock is the dependency's `_now`, fixed here. The harness (routes, mocked
facilitator transport) is the one of tests/test_x402_v2_accept.py: its routers
mount Depends(require_x402_payment) themselves.
"""
from unittest.mock import patch

import pytest

from app.x402.settlement import replay_guard
from tests import test_x402_v2_payment_header as v2h
from tests.test_x402_v2_accept import FALLBACK, _offer, _v1_body_402, gw  # noqa: F401 (gw is a fixture)
from tests.x402_v2_builders import (
    PAYER, authorization, header_for, nonce_hex, receipt_header, v1_payload, v2_payload,
)

NOW = 1_800_000_000
MAIN = ("POST", "/api/v1/stamps/")      # settles in the handler, before its work
PATHS = [MAIN, FALLBACK]                # FALLBACK: settled by the middleware after the work
VERSIONS = [1, 2]


@pytest.fixture(autouse=True)
def clock():
    with patch("app.x402.dependency._now", return_value=NOW, create=True) as fake:
        yield fake


def _pay(version, offer, valid_before, valid_after="0", nonce=None):
    auth = authorization(offer, nonce=nonce)
    auth["validBefore"] = str(valid_before)
    auth["validAfter"] = str(valid_after)
    payload = v1_payload(offer, auth) if version == 1 else v2_payload(offer, auth)
    return header_for(version, payload)


def _send(client, route, headers):
    return client.request(route[0], route[1], headers=headers)


def _assert_refused(r, fac, code):
    assert r.status_code == 402, r.text
    body = _v1_body_402(r)          # fresh accepts; PAYMENT-REQUIRED with v2 enabled
    assert body["code"] == code
    assert "Nothing was charged" in body["message"]
    assert v2h.RAN == []
    assert "settle" not in fac.paths()


# --------------------------------------------------------------------------
# validBefore: at least 120 s left
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
def test_exactly_120_seconds_left_is_accepted(gw, route, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, route, _pay(version, offer, NOW + 120))
    assert r.status_code == 200, r.text
    assert v2h.RAN == ["paid"]
    assert fac.paths() == ["verify", "settle"]
    assert receipt_header(version) in r.headers


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
def test_119_seconds_left_is_refused_before_any_work(gw, route, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, route, _pay(version, offer, NOW + 119))
    _assert_refused(r, fac, "PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON")
    assert receipt_header(version) not in r.headers


@pytest.mark.parametrize("version", VERSIONS)
def test_already_expired_is_refused(gw, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, FALLBACK, _pay(version, offer, NOW - 1))
    _assert_refused(r, fac, "PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON")


@pytest.mark.parametrize("version", VERSIONS)
def test_standard_client_authorization_is_accepted(gw, version):
    """Python x402 1.0.0 (x402/exact.py): validAfter now - 60, validBefore
    now + maxTimeoutSeconds (300), signed a few seconds before verify."""
    client, fac = gw("1,2")
    offer = _offer(client)
    signed = NOW - 5
    r = _send(client, FALLBACK, _pay(version, offer, signed + offer["maxTimeoutSeconds"],
                                     valid_after=signed - 60))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("version", VERSIONS)
def test_uint256_max_valid_before_is_accepted(gw, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, FALLBACK, _pay(version, offer, 2 ** 256 - 1))
    assert r.status_code == 200, r.text


# --------------------------------------------------------------------------
# validAfter: must be in the past
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
def test_valid_after_one_second_ago_is_accepted(gw, route, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, route, _pay(version, offer, NOW + 300, valid_after=NOW - 1))
    assert r.status_code == 200, r.text
    assert v2h.RAN == ["paid"]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
def test_valid_after_now_is_refused_as_not_yet_valid(gw, route, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, route, _pay(version, offer, NOW + 300, valid_after=NOW))
    _assert_refused(r, fac, "PAYMENT_AUTHORIZATION_NOT_YET_VALID")


# --------------------------------------------------------------------------
# A refusal leaves nothing reserved
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version", VERSIONS)
def test_refusal_releases_the_authorization(gw, version, clock):
    client, fac = gw("1,2")
    offer = _offer(client)
    headers = _pay(version, offer, NOW + 300, valid_after=NOW)
    _assert_refused(_send(client, FALLBACK, headers), fac, "PAYMENT_AUTHORIZATION_NOT_YET_VALID")
    clock.return_value = NOW + 1
    r = _send(client, FALLBACK, headers)            # the same authorization, now valid
    assert r.status_code == 200, r.text
    assert fac.paths() == ["verify", "verify", "settle"]


@pytest.mark.parametrize("version", VERSIONS)
def test_refusal_abandons_the_idempotency_key(gw, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    key = {"Idempotency-Key": "k-window"}
    r = _send(client, FALLBACK, {**_pay(version, offer, NOW + 10), **key})
    _assert_refused(r, fac, "PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON")
    fresh = _pay(version, offer, NOW + 300, nonce=nonce_hex("02"))
    r = _send(client, FALLBACK, {**fresh, **key})
    assert r.status_code == 200, r.text
    assert "Idempotent-Replayed" not in r.headers


# --------------------------------------------------------------------------
# Answers that are not "sign a new payment" keep their answer
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version", VERSIONS)
def test_idempotent_replay_with_a_short_lived_authorization_is_still_replayed(gw, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    key = {"Idempotency-Key": "k-replay-window"}
    first = client.post("/api/v1/stamps/", headers={**_pay(version, offer, NOW + 300), **key})
    assert first.status_code == 200
    again = client.post("/api/v1/stamps/",
                        headers={**_pay(version, offer, NOW + 10, nonce=nonce_hex("03")), **key})
    assert again.status_code == 200, again.text
    assert again.headers["Idempotent-Replayed"] == "true"
    assert fac.paths().count("settle") == 1


@pytest.mark.parametrize("version", VERSIONS)
def test_used_authorization_still_gets_already_used(gw, version, clock):
    client, fac = gw("1,2")
    offer = _offer(client)
    headers = _pay(version, offer, NOW + 200)
    assert client.post("/api/v1/stamps/", headers=headers).status_code == 200
    clock.return_value = NOW + 100                  # now under 120 s left
    r = client.post("/api/v1/stamps/", headers=headers)
    assert r.status_code == 402
    assert "already been used" in r.json()["error"]


@pytest.mark.parametrize("version", VERSIONS)
def test_after_work_unknown_outcome_still_gets_its_409(gw, version):
    from app.x402.settlement import AFTER_WORK, outcome_unknown
    client, fac = gw("1,2")
    offer = _offer(client)
    nonce = nonce_hex("5f")
    outcome_unknown.add((PAYER.lower(), nonce), AFTER_WORK)
    r = client.post("/api/v1/stamps/", headers=_pay(version, offer, NOW + 10, nonce=nonce))
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN"


@pytest.mark.parametrize("version", VERSIONS)
def test_before_work_unknown_outcome_retry_is_not_refused_by_the_window(gw, version):
    """A retry of an authorization whose settlement before its work got no
    answer may already have been charged: it goes on to settle (at most once),
    and is never told to sign a new payment because it expires soon."""
    from app.x402.settlement import BEFORE_WORK, outcome_unknown
    client, fac = gw("1,2")
    offer = _offer(client)
    nonce = nonce_hex("6a")
    outcome_unknown.add((PAYER.lower(), nonce), BEFORE_WORK)
    r = client.post("/api/v1/stamps/", headers=_pay(version, offer, NOW + 10, nonce=nonce))
    assert r.status_code == 200, r.text
    assert fac.paths() == ["verify", "settle"]


def test_reservation_is_not_left_behind_after_a_refusal(gw):
    client, fac = gw("1,2")
    offer = _offer(client)
    _assert_refused(_send(client, FALLBACK, _pay(1, offer, NOW + 1)), fac,
                    "PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON")
    from app.x402.settlement import authorization_key
    from app.x402.middleware import decode_payment_header
    payload = decode_payment_header(_pay(1, offer, NOW + 1)["X-PAYMENT"])
    assert replay_guard.reserve(authorization_key(payload))     # free to reserve again


# --------------------------------------------------------------------------
# Window values that are not plain decimal strings (review of #646)
# --------------------------------------------------------------------------

# The v1 model takes any string for validAfter and validBefore; the gateway
# applies the v2 rule (^[0-9]+\Z) itself and fails closed. hex(NOW + 10) is
# an authorization with 10 s left, written in hex.
NOT_DECIMAL = [hex(NOW + 10), "-1", "", " 1800000300", "1800000300 ", "+1800000300", "1_800_000_300"]


@pytest.mark.parametrize("value", NOT_DECIMAL)
@pytest.mark.parametrize("field", ["validBefore", "validAfter"])
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
def test_v1_window_value_that_is_not_decimal_is_refused_before_work(gw, route, field, value):
    client, fac = gw("1,2")
    offer = _offer(client)
    auth = authorization(offer)
    auth["validBefore"], auth["validAfter"] = str(NOW + 300), "0"
    auth[field] = value
    r = _send(client, route, header_for(1, v1_payload(offer, auth)))
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["code"] == "PAYMENT_HEADER_INVALID"
    assert body["detail"]["fields"] == [f"payload.authorization.{field}"]
    assert "X-PAYMENT" in body["message"] and "Nothing was charged" in body["message"]
    assert value.strip() == "" or value.strip() not in body["message"]     # no value echoed
    assert v2h.RAN == []
    assert "settle" not in fac.paths()


def test_v1_malformed_window_refusal_releases_the_authorization_and_the_key(gw):
    client, fac = gw("1,2")
    offer = _offer(client)
    key = {"Idempotency-Key": "k-malformed"}
    auth = authorization(offer)
    auth["validBefore"], auth["validAfter"] = hex(NOW + 300), "0"
    r = _send(client, FALLBACK, {**header_for(1, v1_payload(offer, auth)), **key})
    assert r.status_code == 400, r.text
    auth["validBefore"] = str(NOW + 300)                        # same from + nonce, now decimal
    r = _send(client, FALLBACK, {**header_for(1, v1_payload(offer, auth)), **key})
    assert r.status_code == 200, r.text
    assert "Idempotent-Replayed" not in r.headers


@pytest.mark.parametrize("field", ["validBefore", "validAfter"])
def test_v2_window_value_that_is_not_decimal_is_still_refused_at_decode(gw, field):
    client, fac = gw("1,2")
    offer = _offer(client)
    auth = authorization(offer)
    auth["validBefore"], auth["validAfter"] = str(NOW + 300), "0"
    auth[field] = hex(NOW + 10)
    r = _send(client, FALLBACK, header_for(2, v2_payload(offer, auth)))
    assert r.status_code == 400, r.text
    assert r.json()["code"] == "PAYMENT_HEADER_INVALID"
    assert fac.paths() == []                                    # refused before the facilitator
    assert v2h.RAN == []


# --------------------------------------------------------------------------
# /pool/acquire, "2" alone, and the advertised timeout
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version", VERSIONS)
def test_pool_acquire_payment_is_refused_by_the_window(gw, version):
    """POST /pool/acquire pays through settle_payment_if_offered."""
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, v2h.POOL, _pay(version, offer, NOW + 119))
    _assert_refused(r, fac, "PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON")
    r = _send(client, v2h.POOL, _pay(version, offer, NOW + 120, nonce=nonce_hex("07")))
    assert r.status_code == 200, r.text
    assert v2h.RAN == ["paid"]


@pytest.mark.parametrize("valid_before,valid_after,code", [
    (NOW + 119, "0", "PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON"),
    (NOW + 300, NOW, "PAYMENT_AUTHORIZATION_NOT_YET_VALID"),
])
def test_v2_alone_refusals_are_v2_payment_required(gw, valid_before, valid_after, code):
    client, fac = gw("2")
    r = client.post("/api/v1/stamps/")
    assert r.status_code == 402
    offer = r.json()["accepts"][0]
    offer_v1 = {"scheme": offer["scheme"], "network": golden_v1_network(offer), "asset": offer["asset"],
                "maxAmountRequired": offer["amount"], "payTo": offer["payTo"],
                "maxTimeoutSeconds": offer["maxTimeoutSeconds"], "extra": offer.get("extra"),
                "resource": r.json()["resource"]["url"],
                "description": r.json()["resource"]["description"],
                "mimeType": r.json()["resource"]["mimeType"]}
    r = _send(client, FALLBACK, _pay(2, offer_v1, valid_before, valid_after=valid_after))
    assert r.status_code == 402, r.text
    body = r.json()
    assert body["code"] == code and body["x402Version"] == 2
    assert body["accepts"][0]["amount"] == offer["amount"]
    assert "PAYMENT-REQUIRED" in r.headers
    assert v2h.RAN == []
    assert "settle" not in fac.paths()


def golden_v1_network(offer_v2):
    from app.x402.networks import to_v1
    return to_v1(offer_v2["network"])


def test_minimum_lifetime_is_below_the_advertised_timeout(gw):
    """Standard clients sign validBefore = now + maxTimeoutSeconds. If the
    advertised timeout were not above the minimum, every one would be refused."""
    from app.x402.dependency import AUTHORIZATION_MIN_REMAINING_SECONDS
    client, fac = gw("1,2")
    assert AUTHORIZATION_MIN_REMAINING_SECONDS < _offer(client)["maxTimeoutSeconds"]


# --------------------------------------------------------------------------
# Window values outside uint256 (review round 2 of #646)
# --------------------------------------------------------------------------

# '9' * 5000 is past Python's 4300-digit int() limit; 79 digits and 2**256
# are past uint256. All fit in the v2 header limit and pass the v2 model.
OUT_OF_RANGE = {"5000 digits": "9" * 5000, "79 digits": "1" + "0" * 78, "2**256": str(2 ** 256)}


@pytest.mark.parametrize("value", OUT_OF_RANGE.values(), ids=OUT_OF_RANGE.keys())
@pytest.mark.parametrize("field", ["validBefore", "validAfter"])
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
@pytest.mark.parametrize("version", VERSIONS)
def test_window_value_outside_uint256_is_refused_and_released(gw, version, route, field, value):
    client, fac = gw("1,2")
    offer = _offer(client)
    key = {"Idempotency-Key": f"k-range-{version}"}
    auth = authorization(offer)
    auth["validBefore"], auth["validAfter"] = str(NOW + 300), "0"
    auth[field] = value

    def send():
        payload = v1_payload(offer, auth) if version == 1 else v2_payload(offer, auth)
        return _send(client, route, {**header_for(version, payload), **key})

    r = send()
    assert r.status_code == 400, r.text[:500]
    body = r.json()
    assert body["code"] == "PAYMENT_HEADER_INVALID"
    assert body["detail"]["fields"] == [f"payload.authorization.{field}"]
    assert value not in r.text
    assert v2h.RAN == []
    assert "settle" not in fac.paths()
    # Released: the same key and the same from + nonce, with a valid window.
    auth[field] = str(NOW + 300) if field == "validBefore" else "0"
    r = send()
    assert r.status_code == 200, r.text
    assert "Idempotent-Replayed" not in r.headers
    assert v2h.RAN == ["paid"]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
def test_uint256_max_is_still_accepted_on_both_paths(gw, version, route):
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, route, _pay(version, offer, 2 ** 256 - 1))
    assert r.status_code == 200, r.text
    assert fac.paths() == ["verify", "settle"]


def test_unexpected_error_in_the_check_still_releases(gw):
    """No exception from the window check may leave the reservation or the key held."""
    client, fac = gw("1,2")
    offer = _offer(client)
    key = {"Idempotency-Key": "k-boom"}
    headers = {**_pay(1, offer, NOW + 300), **key}
    with patch("app.x402.dependency._authorization_window_refusal", side_effect=RuntimeError("boom")):
        r = _send(client, FALLBACK, headers)
    assert r.status_code == 500
    r = _send(client, FALLBACK, headers)
    assert r.status_code == 200, r.text
    assert "Idempotent-Replayed" not in r.headers
