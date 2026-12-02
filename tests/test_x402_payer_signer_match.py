"""The facilitator's payer must be the authorization's signer (#647).

The verify answer names a payer, and that payer becomes the owner of what the
request buys. Before #647 it was compared with the signer (`from` of the
EIP-3009 authorization) only on a request with an Idempotency-Key: without
one, a verify answer naming another wallet reached settle and was served.

require_x402_payment now refuses that on every paid request, in both x402
versions, on both settle paths, before the reservation, the Idempotency-Key
lookup, the #646 window check, any work and any settle. The answer is
502 PAYMENT_FACILITATOR_PAYER_MISMATCH (#740), with no offer: the
facilitator's answer contradicts the signed authorization, the payment is
not at fault, and an x402 client must not be invited to sign again. The v1
goldens pin it (tests/golden/x402_v1, `payer_mismatch`). A retry that may
already have been charged (an earlier settlement got no answer) gets its
409 instead. The comparison is
normalize_address(payer) == signer: letter case and a missing 0x do not
count as a difference.

Harness: tests/test_x402_v2_accept.py, whose routers mount
Depends(require_x402_payment) themselves.
"""
import logging

import pytest

from app.x402.settlement import authorization_key, replay_guard
from tests import test_x402_v2_payment_header as v2h
from tests.test_x402_v2_accept import FALLBACK, _offer, _v1_body_402, gw  # noqa: F401 (gw is a fixture)
from tests.x402_v2_builders import PAYER, authorization, header_for, nonce_hex, pay, receipt_header, v1_payload

OTHER = "0x" + "b2" * 20
MAIN = ("POST", "/api/v1/stamps/")      # settles in the handler, before its work
PATHS = [MAIN, FALLBACK]                # FALLBACK: settled by the middleware after the work
VERSIONS = [1, 2]
KEYED = [False, True]
MISMATCH_CODE = "PAYMENT_FACILITATOR_PAYER_MISMATCH"


def _send(client, route, headers):
    return client.request(route[0], route[1], headers=headers)


def _headers(version, offer, nonce=None, key=None):
    headers = pay(version, offer, nonce=nonce)
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _assert_mismatch(r, fac):
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["code"] == MISMATCH_CODE
    detail = body["detail"]
    assert detail["code"] == MISMATCH_CODE
    for part in (body, detail):         # no offer anywhere: nothing to sign again from
        assert "accepts" not in part and "x402Version" not in part and "error" not in part
    assert "PAYMENT-REQUIRED" not in r.headers
    message = body["message"]
    assert message == detail["message"]
    assert "Nothing was settled or charged by this request" in message
    assert "do not sign a new payment" in message
    assert "Retry later" in message and "report it to" in message
    assert "refund" not in message.lower()
    assert v2h.RAN == []
    assert fac.paths() == ["verify"]


@pytest.mark.parametrize("keyed", KEYED, ids=["no-key", "key"])
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
def test_other_payer_is_refused_before_any_work_or_settle(gw, route, version, keyed):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": OTHER}
    r = _send(client, route, _headers(version, offer, key="k-647" if keyed else None))
    _assert_mismatch(r, fac)


@pytest.mark.parametrize("keyed", KEYED, ids=["no-key", "key"])
def test_v1_only_setting_refuses_the_same_way(gw, keyed):
    client, fac = gw("1")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": OTHER}
    r = _send(client, MAIN, _headers(1, offer, key="k-647-v1" if keyed else None))
    _assert_mismatch(r, fac)


@pytest.mark.parametrize("spelling", [PAYER.upper().replace("0X", "0x"), PAYER[2:], PAYER[2:].upper()],
                         ids=["upper", "no-0x", "no-0x-upper"])
@pytest.mark.parametrize("keyed", KEYED, ids=["no-key", "key"])
@pytest.mark.parametrize("version", VERSIONS)
def test_same_wallet_in_another_spelling_is_accepted(gw, version, keyed, spelling):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": spelling}
    r = _send(client, MAIN, _headers(version, offer, key="k-647-same" if keyed else None))
    assert r.status_code == 200, r.text
    assert v2h.RAN == ["paid"]
    assert fac.paths() == ["verify", "settle"]
    assert receipt_header(version) in r.headers


@pytest.mark.parametrize("payer", [None, ""], ids=["null", "empty"])
@pytest.mark.parametrize("version", VERSIONS)
def test_missing_payer_keeps_the_not_an_address_refusal(gw, version, payer):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": payer}
    r = _send(client, MAIN, _headers(version, offer))
    assert r.status_code == 402, r.text
    assert r.json()["error"] == "Payment verification failed: payer is not a valid address"
    assert v2h.RAN == []
    assert fac.paths() == ["verify"]


@pytest.mark.parametrize("version", VERSIONS)
def test_refusal_leaves_nothing_reserved(gw, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    headers = _headers(version, offer, nonce=nonce_hex("47"))
    fac.verify = {"isValid": True, "payer": OTHER}
    _assert_mismatch(_send(client, FALLBACK, headers), fac)
    fac.verify = None                               # a correct answer this time
    r = _send(client, FALLBACK, headers)            # the same authorization
    assert r.status_code == 200, r.text
    assert fac.paths() == ["verify", "verify", "settle"]


@pytest.mark.parametrize("version", VERSIONS)
def test_refusal_leaves_no_idempotency_entry(gw, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": OTHER}
    _assert_mismatch(_send(client, MAIN, _headers(version, offer, key="k-647-entry")), fac)
    fac.verify = None
    r = _send(client, MAIN, _headers(version, offer, nonce=nonce_hex("48"), key="k-647-entry"))
    assert r.status_code == 200, r.text
    assert "Idempotent-Replayed" not in r.headers
    assert fac.paths().count("settle") == 1


def test_refused_authorization_is_free_to_reserve(gw):
    client, fac = gw("1,2")
    offer = _offer(client)
    auth = authorization(offer, nonce=nonce_hex("49"))
    fac.verify = {"isValid": True, "payer": OTHER}
    _assert_mismatch(_send(client, MAIN, header_for(1, v1_payload(offer, auth))), fac)
    from app.x402.middleware import decode_payment_header
    payload = decode_payment_header(header_for(1, v1_payload(offer, auth))["X-PAYMENT"])
    assert replay_guard.reserve(authorization_key(payload))


@pytest.mark.parametrize("version", VERSIONS)
def test_after_work_unknown_outcome_keeps_its_409(gw, version):
    """A possibly charged retry is told to check its nonce, not the mismatch."""
    from app.x402.settlement import AFTER_WORK, outcome_unknown
    client, fac = gw("1,2")
    offer = _offer(client)
    nonce = nonce_hex("4a")
    outcome_unknown.add((PAYER.lower(), nonce), AFTER_WORK)
    fac.verify = {"isValid": True, "payer": OTHER}
    r = _send(client, MAIN, _headers(version, offer, nonce=nonce))
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN"
    assert "settle" not in fac.paths()


@pytest.mark.parametrize("keyed", KEYED, ids=["no-key", "key"])
@pytest.mark.parametrize("version", VERSIONS)
def test_before_work_unknown_outcome_retry_with_other_payer_gets_its_409(gw, version, keyed):
    """A retry whose earlier settlement before its work got no answer may
    already have been charged: never a payable 402, its 409 as for a refusal
    at verify, and nothing is settled."""
    from app.x402.settlement import BEFORE_WORK, outcome_unknown
    client, fac = gw("1,2")
    offer = _offer(client)
    nonce = nonce_hex("4b")
    outcome_unknown.add((PAYER.lower(), nonce), BEFORE_WORK)
    fac.verify = {"isValid": True, "payer": OTHER}
    r = _send(client, MAIN, _headers(version, offer, nonce=nonce, key="k-647-bw" if keyed else None))
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN"
    assert detail["nonce"] == nonce
    assert "accepts" not in r.json() and "accepts" not in detail
    assert "PAYMENT-REQUIRED" not in r.headers
    assert v2h.RAN == []
    assert fac.paths() == ["verify"]
    assert outcome_unknown.contains((PAYER.lower(), nonce))      # still remembered


def test_mismatch_is_logged_with_both_addresses(gw, caplog):
    caplog.set_level(logging.WARNING, logger="app.x402.dependency")
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": OTHER}
    _assert_mismatch(_send(client, MAIN, _headers(2, offer)), fac)
    lines = [rec.getMessage() for rec in caplog.records if "facilitator reported payer" in rec.getMessage()]
    assert any(repr(OTHER) in line and repr(PAYER.lower()) in line for line in lines), lines


@pytest.mark.parametrize("version", VERSIONS)
def test_other_payer_is_refused_on_the_pool(gw, version):
    """The pool's optional payment (settle_payment_if_offered) is checked the same way."""
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": OTHER}
    r = _send(client, v2h.POOL, _headers(version, offer))
    _assert_mismatch(r, fac)


@pytest.mark.parametrize("spelling", [PAYER.upper().replace("0X", "0x"), PAYER[2:], PAYER[2:].upper()],
                         ids=["upper", "no-0x", "no-0x-upper"])
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("route", PATHS, ids=["main", "fallback"])
def test_the_canonical_signer_is_the_payer_from_here_on(gw, monkeypatch, route, version, spelling):
    """Accepted in another spelling, the payer handed on is the canonical
    signer: in request.state, the audit records and the receipt."""
    from app.x402.audit import read_audit_log
    seen = []
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": spelling}
    start = len(read_audit_log(max_entries=100000))
    real_settle = v2h.settle_payment

    async def settle_and_note(request):     # what the main route's handler sees
        seen.append(getattr(request.state, "x402_payer", None))
        await real_settle(request)

    monkeypatch.setattr(v2h, "settle_payment", settle_and_note)
    r = _send(client, route, _headers(version, offer, key="k-647-canon"))
    assert r.status_code == 200, r.text
    assert seen == ([PAYER.lower()] if route == MAIN else [])
    everything = read_audit_log(max_entries=100000)          # most recent first
    events = everything[:len(everything) - start]
    wallets = {e.get("wallet_address") for e in events if e.get("event_type") in
               ("payment_settled", "payment_delivered")}
    assert wallets == {PAYER.lower()}, events
    if version == 2:
        from app.x402 import codec_v2
        receipt = codec_v2.decode_payment_response(r.headers[receipt_header(2)])
        assert receipt.payer == PAYER.lower()


@pytest.mark.parametrize("version", VERSIONS)
def test_matching_payer_is_served(gw, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    r = _send(client, FALLBACK, _headers(version, offer))
    assert r.status_code == 200, r.text
    assert fac.paths() == ["verify", "settle"]


def test_receipt_keeps_the_signed_spelling_of_the_canonical_payer():
    """x402_payer is stored lowercase (#647); the v2 receipt names the wallet as
    the client signed it, checksum case included."""
    from types import SimpleNamespace
    from app.x402.middleware import _receipt_payer
    checksummed = "0x" + "A1" * 10 + "a1" * 10
    auth = SimpleNamespace(from_=checksummed)
    payment = SimpleNamespace(exact_payload=SimpleNamespace(authorization=auth))
    state = SimpleNamespace(x402_payer=checksummed.lower(), x402_payment=payment)
    assert _receipt_payer(SimpleNamespace(state=state)) == checksummed
