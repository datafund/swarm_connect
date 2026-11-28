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
