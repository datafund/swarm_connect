"""The facilitator fields an x402 v1 receipt carries are checked (#651).

X-PAYMENT-RESPONSE used to be the facilitator's v1 SettleResponse passed on
unchanged: its network, payer and errorReason reached the header with no
check and no size limit (a 200 KB errorReason gave a 267 KB header), and an
Idempotency-Key replay stored that header and sent it again. Now, as
settlement.checked_settlement does for `transaction`:

- a payer that is not a 0x address is replaced by the verified payer;
- a network that is not a known x402 network is replaced by the configured one;
- an errorReason that is not a short machine code (the #576 grammar) is dropped.

A valid answer is encoded byte for byte as before (the #599 goldens).
"""
import base64
import json
import types

import pytest

from app.core.config import settings
from app.x402.encoding import safe_base64_encode
from app.x402.middleware import encode_payment_response
from app.x402.models_v1 import SettleResponse
from tests.test_x402_v1_golden import PAYER, TX, gateway, payment_header  # noqa: F401  (fixture)

HUGE = "x" * 200_000
# Every checked receipt is small: a hash, an address, a network name, a code.
MAX_HEADER = 512


def _old_encoding(settle):
    """X-PAYMENT-RESPONSE as it was encoded before #651."""
    return safe_base64_encode(json.dumps(settle.model_dump(by_alias=True)).encode("utf-8"))


def _decode(header):
    return json.loads(base64.b64decode(header))


def _request(payer=PAYER, signer=None):
    """A request.state as the dependency leaves it for a verified v1 payment."""
    authorization = types.SimpleNamespace(from_=signer if signer is not None else payer)
    payment = types.SimpleNamespace(payload=types.SimpleNamespace(authorization=authorization))
    return types.SimpleNamespace(state=types.SimpleNamespace(x402_payer=payer, x402_payment=payment))


@pytest.fixture
def sepolia(monkeypatch):
    monkeypatch.setattr(settings, "X402_NETWORK", "base-sepolia")


# --------------------------------------------------------------------------
# Valid answers: byte-identical
# --------------------------------------------------------------------------

VALID = [
    dict(success=True, transaction=TX, network="base-sepolia", payer=PAYER),
    dict(success=True, transaction=TX, network="base-sepolia", payer=PAYER, error_reason="settled_ok_2"),
    dict(success=True, transaction=None, network=None, payer=None),
    dict(success=True, transaction="", network="base-sepolia", payer=PAYER),
    dict(success=True, transaction=TX, network="eip155:84532", payer="0x" + "AbCd" * 10),
    # A known network that is not the configured one: the #599 golden for a
    # gateway on base records this answer from its fake facilitator.
    dict(success=True, transaction=TX, network="base", payer=PAYER),
    dict(success=True, transaction=TX, network="base-sepolia", payer=PAYER, error_reason="a" * 64),
]


@pytest.mark.parametrize("fields", VALID)
@pytest.mark.parametrize("with_request", [False, True])
def test_valid_answers_are_encoded_byte_for_byte_as_before(sepolia, fields, with_request):
    settle = SettleResponse(**fields)
    request = _request() if with_request else None
    assert encode_payment_response(settle, request) == _old_encoding(settle)


# --------------------------------------------------------------------------
# Each invalid field, unit level (including types a parsed answer cannot have)
# --------------------------------------------------------------------------

def _settle(**fields):
    base = dict(success=True, transaction=TX, network="base-sepolia", payer=PAYER, error_reason=None)
    base.update(fields)
    # model_construct: no validation, so any type reaches the encoder, as from
    # a facilitator client that does not parse into the model.
    return SettleResponse.model_construct(**base)


@pytest.mark.parametrize("reason", [HUGE, "Not a code", "insufficient_funds\r\nX-Evil: 1", "a" * 65, "",
                                    "☃", 123, 1.5, True, ["insufficient_funds"], {"code": "x"}])
def test_an_error_reason_that_is_not_a_short_code_is_dropped(sepolia, reason):
    header = encode_payment_response(_settle(error_reason=reason), _request())
    assert len(header) < MAX_HEADER
    assert _decode(header) == {"success": True, "errorReason": None, "transaction": TX,
                               "network": "base-sepolia", "payer": PAYER}


@pytest.mark.parametrize("payer", [HUGE, "not-an-address", "0x" + "a1" * 19, "0x" + "a1" * 21,
                                   "0x" + "zz" * 20, ("0x" + "a1" * 20) + "\n", "", 123, ["0x" + "a1" * 20]])
def test_a_payer_that_is_not_an_address_is_replaced_by_the_verified_payer(sepolia, payer):
    header = encode_payment_response(_settle(payer=payer), _request())
    assert len(header) < MAX_HEADER
    assert _decode(header)["payer"] == PAYER


def test_the_replacement_payer_is_the_signers_own_spelling(sepolia):
    signer = "0x" + "A1" * 20
    header = encode_payment_response(_settle(payer="nobody"), _request(payer=signer.lower(), signer=signer))
    assert _decode(header)["payer"] == signer


def test_without_a_verified_payer_an_unusable_payer_is_left_out(sepolia):
    assert _decode(encode_payment_response(_settle(payer="nobody")))["payer"] is None
    request = _request(payer="not-an-address", signer="also-not")
    assert _decode(encode_payment_response(_settle(payer="nobody"), request))["payer"] is None


@pytest.mark.parametrize("network", [HUGE, "polygon", "Base", "eip155:1", "base-sepolia\r\n", "",
                                     "☃", 84532, ["base-sepolia"], {"n": 1}])
@pytest.mark.parametrize("configured,v1_name", [("base-sepolia", "base-sepolia"), ("eip155:8453", "base")])
def test_a_network_that_is_not_known_is_replaced_by_the_configured_one(monkeypatch, network, configured, v1_name):
    monkeypatch.setattr(settings, "X402_NETWORK", configured)
    header = encode_payment_response(_settle(network=network), _request())
    assert len(header) < MAX_HEADER
    assert _decode(header)["network"] == v1_name


@pytest.mark.parametrize("tx", [HUGE, "0x" + "ab" * 31, 5, ["x"]])
def test_a_stored_receipt_with_an_unusable_transaction_is_rechecked_to_unknown(sepolia, tx):
    """On a settle path checked_settlement has already made it unknown (the
    huge_transaction case below); a receipt read back from the store is
    checked here."""
    from app.x402.middleware import recheck_stored_v1_receipt
    stored = safe_base64_encode(json.dumps({"success": True, "errorReason": None, "transaction": tx,
                                            "network": "base-sepolia", "payer": PAYER}))
    assert _decode(recheck_stored_v1_receipt(stored, PAYER))["transaction"] is None


def test_all_fields_unusable_at_once_give_a_small_receipt(sepolia):
    settle = _settle(error_reason=HUGE, network=HUGE, payer=HUGE)
    header = encode_payment_response(settle, _request())
    assert len(header) < MAX_HEADER
    assert _decode(header) == {"success": True, "errorReason": None, "transaction": TX,
                               "network": "base-sepolia", "payer": PAYER}


def test_a_plain_object_without_the_fields_is_encoded_without_raising(sepolia):
    """The encoder runs after settlement: it must never turn a paid result
    into a 500."""
    header = encode_payment_response(types.SimpleNamespace(success=True), _request())
    assert _decode(header) == {"success": True, "errorReason": None, "transaction": None,
                               "network": None, "payer": None}


# --------------------------------------------------------------------------
# Every path that encodes a v1 receipt, and the Idempotency-Key replay
# --------------------------------------------------------------------------

# /api/v1/stamps/ settles in the handler (settle_payment, before delivery);
# /api/v1/data/ is settled by the middleware after the response.
PATHS = ["/api/v1/stamps/", "/api/v1/data/"]

BAD_ANSWERS = {
    "huge_error_reason": ({"errorReason": HUGE}, {"errorReason": None}),
    "free_text_error_reason": ({"errorReason": "Error: RPC https://rpc.example\nbody"}, {"errorReason": None}),
    "payer_not_address": ({"payer": "not-an-address"}, {"payer": PAYER}),
    "huge_payer": ({"payer": HUGE}, {"payer": PAYER}),
    "unknown_network": ({"network": "polygon"}, {"network": "base-sepolia"}),
    "huge_network": ({"network": HUGE}, {"network": "base-sepolia"}),
    "huge_transaction": ({"transaction": HUGE}, {"transaction": None}),
}


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("case", sorted(BAD_ANSWERS))
def test_every_settle_path_sends_only_the_checked_receipt(gateway, path, case):  # noqa: F811
    client, fac = gateway("base-sepolia")
    sent, checked = BAD_ANSWERS[case]
    fac.settle = {"success": True, "transaction": TX, "network": "base-sepolia", "payer": PAYER, **sent}
    r = client.post(path, headers={"X-PAYMENT": payment_header("base-sepolia", nonce_byte="31")})
    assert r.status_code == 200, r.text
    header = r.headers["X-PAYMENT-RESPONSE"]
    assert len(header) < MAX_HEADER
    expected = {"success": True, "errorReason": None, "transaction": TX, "network": "base-sepolia",
                "payer": PAYER, **checked}
    assert _decode(header) == expected


@pytest.mark.parametrize("path", PATHS)
def test_a_valid_answer_is_sent_unchanged_on_every_settle_path(gateway, path):  # noqa: F811
    client, fac = gateway("base-sepolia")
    fac.settle = {"success": True, "transaction": TX, "network": "base-sepolia", "payer": PAYER,
                  "errorReason": "ok_code"}
    r = client.post(path, headers={"X-PAYMENT": payment_header("base-sepolia", nonce_byte="32")})
    assert r.status_code == 200, r.text
    assert r.headers["X-PAYMENT-RESPONSE"] == _old_encoding(SettleResponse.model_validate(fac.settle))


@pytest.mark.parametrize("path", PATHS)
def test_the_idempotent_replay_stores_and_returns_only_the_checked_receipt(gateway, path):  # noqa: F811
    from app.x402.idempotency import idempotency_store
    client, fac = gateway("base-sepolia")
    fac.settle = {"success": True, "transaction": TX, "network": HUGE, "payer": "nobody", "errorReason": HUGE}
    headers = {"X-PAYMENT": payment_header("base-sepolia", nonce_byte="33"), "Idempotency-Key": "k-651"}
    # A retry signs a new authorization; the key makes it a replay.
    retry = {**headers, "X-PAYMENT": payment_header("base-sepolia", nonce_byte="43")}
    first = client.post(path, headers=headers)
    assert first.status_code == 200, first.text
    checked = first.headers["X-PAYMENT-RESPONSE"]
    assert _decode(checked) == {"success": True, "errorReason": None, "transaction": TX,
                                "network": "base-sepolia", "payer": PAYER}

    stored = [e["headers"]["x-payment-response"] for e in idempotency_store._entries.values()
              if "x-payment-response" in (e.get("headers") or {})]
    assert stored == [checked]

    replay = client.post(path, headers=retry)
    assert replay.status_code == 200, replay.text
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.headers["X-PAYMENT-RESPONSE"] == checked
    assert [c["path"] for c in fac.calls].count("settle") == 1


@pytest.mark.parametrize("path", PATHS)
def test_a_receipt_stored_before_the_check_is_checked_on_replay(gateway, path):  # noqa: F811
    """An entry written by an older gateway (entries live 24 hours) holds the
    facilitator's answer unchecked: the replay sends the checked receipt."""
    from app.x402.idempotency import idempotency_store
    client, fac = gateway("base-sepolia")
    headers = {"X-PAYMENT": payment_header("base-sepolia", nonce_byte="34"), "Idempotency-Key": "k-651-old"}
    # A retry signs a new authorization; the key makes it a replay.
    retry = {**headers, "X-PAYMENT": payment_header("base-sepolia", nonce_byte="44")}
    assert client.post(path, headers=headers).status_code == 200
    unchecked = SettleResponse(success=True, transaction=TX, network=HUGE, payer="nobody", error_reason=HUGE)
    [entry] = [e for e in idempotency_store._entries.values() if "x-payment-response" in (e.get("headers") or {})]
    entry["headers"]["x-payment-response"] = _old_encoding(unchecked)

    replay = client.post(path, headers=retry)
    assert replay.status_code == 200, replay.text
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert _decode(replay.headers["X-PAYMENT-RESPONSE"]) == {
        "success": True, "errorReason": None, "transaction": TX, "network": "base-sepolia", "payer": PAYER}


def test_a_stored_receipt_gets_no_payer_from_a_replay_payer_that_is_not_an_address(sepolia):
    from app.x402.middleware import recheck_stored_v1_receipt
    stored = safe_base64_encode(json.dumps({"success": True, "errorReason": None, "transaction": TX,
                                            "network": "base-sepolia", "payer": "nobody"}))
    assert _decode(recheck_stored_v1_receipt(stored, "not-an-address"))["payer"] is None
    assert _decode(recheck_stored_v1_receipt(stored, PAYER))["payer"] == PAYER


@pytest.mark.parametrize("damaged", ["not base64 !!", base64.b64encode(b"not json").decode(),
                                     base64.b64encode(b"[1, 2]").decode(), base64.b64encode(b'"text"').decode(),
                                     base64.b64encode(b"\xff\xfe").decode(), 123, None])
def test_a_stored_value_that_is_not_a_receipt_is_not_rechecked(sepolia, damaged):
    """None: the replay then applies its earlier rule for stored headers
    (printable ASCII only, tests/test_x402_v2_accept.py)."""
    from app.x402.middleware import recheck_stored_v1_receipt
    assert recheck_stored_v1_receipt(damaged, PAYER) is None
