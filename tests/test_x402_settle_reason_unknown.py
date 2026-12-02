"""Settle refusals: definite only on an allowlist, otherwise unknown (#660).

A `success: false` settle answer is a definite refusal only when it carries no
valid transaction hash and its reason is a code @x402/evm 2.5.0 or 2.30.0
returns before broadcasting anything (settlement.DEFINITE_SETTLE_REFUSALS);
everything else is an unknown outcome. The trade-off: a rare definite refusal
with unexpected wording is answered as unknown, and keeps its Idempotency-Key
for 24 h. What made the rule necessary: in production, x402.org's v1
facilitator put a multi-line viem error from eth_sendRawTransaction in
errorReason, and in @x402/evm 2.5.0 the exact EIP-3009 settle path answers `success: false`
with plain `transaction_failed` (v1 and v2) and an empty transaction from one
catch around both writeContract and waitForTransactionReceipt (its Permit2
path: `transaction_failed: <message>`). In 2.30.0, which matches what the
staging facilitator answered, a receipt wait that throws after the broadcast
answers `settlement_pending` with the transaction, and a send or simulation
failure answers `invalid_exact_evm_transaction_failed` (also used for a
reverted receipt; unknown either way). `unexpected_settle_error` is in
neither version. Either way the transfer can still be mined until validBefore
has passed. Such an answer is an unknown outcome, not a refusal: at both settle sites (settle_payment before the work,
the middleware fallback after it), in both x402 versions, it must take the
path a facilitator exception takes. Definite refusals stay byte for byte as
they were (tests/golden/x402_settle_refusals.json, captured on the code before
#660; regenerated only with X402_GOLDEN_REGENERATE=1, never to make a change
pass).

The harness is tests/test_x402_v2_accept.py's: the gateway's own facilitator
client on a mocked HTTP transport, v1 and v2 enabled.
"""
import json
import os
from pathlib import Path

import pytest

from app.services.metrics import x402_settlements_total
from app.x402 import settlement as st
from tests import test_x402_v2_payment_header as v2h
from tests.test_x402_v2_accept import FALLBACK, _offer, gw  # noqa: F401  (gw is a fixture)
from tests.x402_v2_builders import PAYER, nonce_hex, other_receipt_header, pay, receipt_header

GOLDEN = Path(__file__).parent / "golden" / "x402_settle_refusals.json"
REGENERATE = os.environ.get("X402_GOLDEN_REGENERATE") == "1"

BEFORE = ("POST", "/api/v1/stamps/")    # settles in the handler, before the work
AFTER = FALLBACK                        # settled by the middleware, after the work
SITES = {"before_work": BEFORE, "after_work": AFTER}
VERSIONS = [1, 2]
RESULTS = ("settled", "refused", "error", "settled_not_delivered", "refused_after_unknown")

UNKNOWN_REASONS = [
    "transaction_failed",
    "invalid_exact_evm_transaction_failed",
    "unexpected_settle_error",
    "transaction_failed: timed out waiting for the receipt",
]


def _network(version):
    return "base-sepolia" if version == 1 else "eip155:84532"


def _answer(version, reason="__none__"):
    body = {"success": False, "transaction": "", "network": _network(version), "payer": PAYER}
    if reason != "__none__":
        body["errorReason"] = reason
    return body


def _counts(version):
    return {r: x402_settlements_total.labels(result=r, version=str(version))._value.get() for r in RESULTS}


def _moved(before, after):
    return {r: after[r] - before[r] for r in RESULTS if after[r] != before[r]}


def _send(client, route, headers):
    return client.request(route[0], route[1], headers=headers)


def _key(nonce):
    return (PAYER.lower(), nonce)


def _audit_lines():
    from app.x402.audit import get_audit_log_path
    path = get_audit_log_path()
    return path.read_text().splitlines() if path.exists() else []


def _new_audit(before_lines):
    """The audit records written since `before_lines`, without the fields that
    differ on every run (timestamp, request id)."""
    out = []
    for line in _audit_lines()[len(before_lines):]:
        if line.strip():
            event = json.loads(line)
            event.pop("timestamp", None)
            event.pop("request_id", None)
            out.append(event)
    return out


def _unknown_audit(reason):
    """The audit reason the #660 path writes; the runbook's refund procedure
    matches on it (docs/mainnet-runbook.md). Since #741 the facilitator's
    reason in it is escaped on one line and cut at 2000 characters
    (log_text.audit_text); machine codes are unchanged."""
    from app.core.log_text import audit_text
    return f"facilitator reported {audit_text(reason)} (the transaction may have been sent)"


def _assert_unknown_audited(events, reason, nonce, version, transaction_hash=None):
    failed = [e for e in events if e["event_type"] == "payment_failed"]
    expected = {"reason": _unknown_audit(reason), "stage": "settle", "nonce": nonce, "x402_version": version}
    if transaction_hash is not None:
        expected["transaction_hash"] = transaction_hash
    assert [e["data"] for e in failed] == [expected]
    assert failed[0]["wallet_address"].lower() == PAYER.lower()
    # Not a refusal: no payment_settled record (success false) is written.
    assert [e for e in events if e["event_type"] == "payment_settled"] == []


def _unknown_body(r):
    """The JSON body without the per-request nonce, to compare two answers."""
    body = r.json()
    for d in (body, body.get("detail") if isinstance(body.get("detail"), dict) else {}):
        d.pop("nonce", None)
    return body


# --------------------------------------------------------------------------
# The classifier: an allowlist of definite refusals
# --------------------------------------------------------------------------

# The codes the @x402/evm 2.5.0 and 2.30.0 EIP-3009 facilitators return
# before anything is broadcast (settlement.py lists where each comes from).
# Kept here as an independent copy: a code added to or dropped from the
# gateway's set fails test_definite_set_is_exactly_this.
DEFINITE_CODES = sorted([
    # 2.5.0 (v1 and v2 verify, returned by settle before writeContract)
    "insufficient_funds", "invalid_exact_evm_payload_authorization_valid_after",
    "invalid_exact_evm_payload_authorization_valid_before",
    "invalid_exact_evm_payload_authorization_value", "invalid_exact_evm_payload_recipient_mismatch",
    "invalid_exact_evm_payload_signature", "invalid_exact_evm_payload_undeployed_smart_wallet",
    "missing_eip712_domain", "network_mismatch", "unsupported_scheme", "invalid_network",
    "invalid_scheme",
    # not a pre-send code: only 2.5.0 returns it, after a reverted receipt, with
    # the hash; definite without a hash by the maintainer's decision
    "invalid_transaction_state",
    # 2.30.0
    "invalid_exact_evm_payload", "invalid_exact_evm_scheme", "invalid_exact_evm_network_mismatch",
    "invalid_exact_evm_missing_eip712_domain", "invalid_exact_evm_recipient_mismatch",
    "invalid_exact_evm_signature", "invalid_exact_evm_non_canonical_signature",
    "invalid_exact_evm_failed_to_verify_signature", "invalid_exact_evm_failed_to_parse_signature",
    "invalid_exact_evm_authorization_value", "invalid_exact_evm_payload_authorization_value_mismatch",
    "invalid_exact_evm_token_name_mismatch", "invalid_exact_evm_token_version_mismatch",
    "invalid_exact_evm_eip3009_not_supported", "invalid_exact_evm_nonce_already_used",
    "invalid_exact_evm_insufficient_balance", "invalid_exact_evm_transaction_simulation_failed",
    "asset_not_deployed_contract", "eip6492_factory_not_allowed",
])
TX_HASH = "0x" + "cd" * 32

RPC_ERROR = ("Missing or invalid parameters.\nDouble check you have provided the correct parameters.\n\n"
             "Request Arguments:\n  chain: Base Sepolia (id: 84532)\n\nContract Call:\n"
             "  function: transferWithAuthorization(address from, address to, uint256 value)\n\n"
             "Details: eth_sendRawTransaction failed\nVersion: viem@2.0.0")


def _definite(reason, transaction=""):
    return st.settle_refusal_is_definite(reason, transaction)


def test_definite_set_is_exactly_this():
    assert sorted(st.DEFINITE_SETTLE_REFUSALS) == DEFINITE_CODES


@pytest.mark.parametrize("code", DEFINITE_CODES)
@pytest.mark.parametrize("transaction", ["", None, "0x", "0x" + "cd" * 31, "not a hash", 0, b"x",
                                         {"h": TX_HASH}, "0x" + "cd" * 32 + "\n", " " + TX_HASH])
def test_a_definite_code_without_a_valid_hash_is_definite(code, transaction):
    assert _definite(code, transaction) is True
    assert _definite("  " + code.upper() + "\n", transaction) is True


@pytest.mark.parametrize("code", DEFINITE_CODES)
def test_any_answer_with_a_valid_hash_is_unknown(code):
    assert _definite(code, TX_HASH) is False
    assert _definite(code, "0x" + "CD" * 32) is False


@pytest.mark.parametrize("reason", UNKNOWN_REASONS + [
    "settlement_pending", "SETTLEMENT_PENDING ", "settlement_pending: request timed out",
    "TRANSACTION_FAILED", "  invalid_exact_evm_transaction_failed\n", "Unexpected_Settle_Error",
    "invalid_exact_svm_transaction_failed", "invalid_exact_evm_transfer_event_mismatch",
    "transaction_failed:" + "x" * 100000, "Transaction_Failed: multi\nline\ntext",
    # Returned after a broadcast (or a deployment), or not on the EIP-3009 path.
    "smart_wallet_deployment_failed", "erc20_approval_tx_failed", "permit2_invalid_nonce",
    # Codes the libraries do not have, or near misses of listed ones.
    "invalid_signature", "expired", "unknown", "settle_failed", "nonce_used", "pending",
    "insufficient_funds_x", "xinsufficient_funds", "insufficient funds", "insufficient_funds:",
    "insufficient_funds: more", "invalid_exact_evm_nonce_already_used;",
    # Free text, missing or odd.
    RPC_ERROR, "execution reverted\nwith a second line", "", "   ", "\n",
    "x" * 100000, "insufficient_funds" * 10000, "a" * 65,
])
def test_everything_else_is_unknown(reason):
    assert _definite(reason) is False
    assert _definite(reason, TX_HASH) is False


@pytest.mark.parametrize("reason", [None, 0, 1, 3.5, True, b"insufficient_funds",
                                    bytearray(b"insufficient_funds"), ["insufficient_funds"],
                                    {"insufficient_funds": 1}, object()])
@pytest.mark.parametrize("transaction", ["", None, TX_HASH, 7, object()])
def test_the_classifier_is_total(reason, transaction):
    assert _definite(reason, transaction) is False


# --------------------------------------------------------------------------
# settle_payment (before the work)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version,status", [(1, 200), (2, 200), (2, 400)])
@pytest.mark.parametrize("reason", UNKNOWN_REASONS)
def test_before_work_unknown_reason_is_an_unknown_outcome(gw, version, status, reason):
    client, fac = gw("1,2")
    offer = _offer(client)
    # What a facilitator exception gets here today: the reference answer.
    fac.settle_status, fac.settle = 500, {"oops": True}
    reference = _send(client, BEFORE, pay(version, offer, nonce=nonce_hex("0e")))
    assert reference.status_code == 502, reference.text

    fac.settle_status, fac.settle = status, _answer(version, reason)
    before, audit = _counts(version), _audit_lines()
    r = _send(client, BEFORE, pay(version, offer, nonce=nonce_hex("01")))
    assert r.status_code == 502, r.text
    _assert_unknown_audited(_new_audit(audit), reason, nonce_hex("01"), version)
    assert r.json()["detail"]["code"] == "PAYMENT_SETTLEMENT_UNAVAILABLE"
    assert r.json()["detail"]["nonce"] == nonce_hex("01")
    assert r.headers["X-Payment-Mode"] == "failed"
    assert r.headers["X-Payment-Status"] == "settlement_unknown"
    assert "reason" not in r.json()["detail"] and "accepts" not in r.text
    assert reason not in r.text                      # no facilitator text reaches the caller
    assert _unknown_body(r) == _unknown_body(reference)
    assert sorted(k for k in r.headers if k != "content-length") == \
        sorted(k for k in reference.headers if k != "content-length")
    assert _moved(before, _counts(version)) == {"error": 1}
    assert st.outcome_unknown.kind(_key(nonce_hex("01"))) == st.BEFORE_WORK
    assert v2h.RAN == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("retry_refused_at", ["verify", "settle"])
def test_before_work_retry_of_the_same_authorization_gets_409(gw, version, retry_refused_at):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _answer(version, "invalid_exact_evm_transaction_failed")
    headers = pay(version, offer, nonce=nonce_hex("02"))
    assert _send(client, BEFORE, headers).status_code == 502
    if retry_refused_at == "verify":
        fac.verify = {"isValid": False, "invalidReason": "invalid_exact_evm_nonce_already_used",
                      "payer": PAYER}
    else:
        fac.settle = _answer(version, "invalid_exact_evm_nonce_already_used")
    before = _counts(version)
    r = _send(client, BEFORE, headers)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN"
    assert r.headers["X-Payment-Status"] == "settlement_unknown"
    assert "accepts" not in r.text
    assert _moved(before, _counts(version)) == {"refused_after_unknown": 1}
    assert v2h.RAN == []


@pytest.mark.parametrize("version", VERSIONS)
def test_before_work_retry_that_settles_is_delivered_once(gw, version):
    """The documented recovery still works: the same authorization, settled."""
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _answer(version, "transaction_failed")
    headers = pay(version, offer, nonce=nonce_hex("03"))
    assert _send(client, BEFORE, headers).status_code == 502
    fac.settle = None
    assert _send(client, BEFORE, headers).status_code == 200
    assert v2h.RAN == ["paid"]
    assert st.outcome_unknown.kind(_key(nonce_hex("03"))) is None


# --------------------------------------------------------------------------
# The middleware fallback (after the work)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version,status", [(1, 200), (2, 200), (2, 400)])
@pytest.mark.parametrize("reason", UNKNOWN_REASONS)
def test_after_work_unknown_reason_is_an_unknown_outcome(gw, version, status, reason):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle_status, fac.settle = 500, {"oops": True}
    reference = _send(client, AFTER, pay(version, offer, nonce=nonce_hex("0e")))
    assert reference.status_code == 502, reference.text

    fac.settle_status, fac.settle = status, _answer(version, reason)
    before, audit = _counts(version), _audit_lines()
    r = _send(client, AFTER, pay(version, offer, nonce=nonce_hex("04")))
    assert r.status_code == 502, r.text
    _assert_unknown_audited(_new_audit(audit), reason, nonce_hex("04"), version)
    body = r.json()
    assert body["code"] == body["detail"]["code"] == "PAYMENT_SETTLEMENT_UNKNOWN"
    assert body["nonce"] == nonce_hex("04")
    assert r.headers["X-Payment-Mode"] == "failed"
    assert r.headers["X-Payment-Status"] == "settlement_unknown"
    assert receipt_header(version) not in r.headers and other_receipt_header(version) not in r.headers
    assert "reference" not in body                   # the unpaid result is withheld
    assert reason not in r.text
    assert _unknown_body(r) == _unknown_body(reference)
    assert sorted(k for k in r.headers if k != "content-length") == \
        sorted(k for k in reference.headers if k != "content-length")
    assert _moved(before, _counts(version)) == {"error": 1}
    assert st.outcome_unknown.kind(_key(nonce_hex("04"))) == st.AFTER_WORK


@pytest.mark.parametrize("version", VERSIONS)
def test_after_work_retry_is_stopped_before_the_work_runs_again(gw, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _answer(version, "invalid_exact_evm_transaction_failed")
    headers = pay(version, offer, nonce=nonce_hex("05"))
    assert _send(client, AFTER, headers).status_code == 502
    ran = list(v2h.RAN)
    st.replay_guard.reset()          # also once the reservation has lapsed
    fac.settle = None
    r = _send(client, AFTER, headers)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN"
    assert r.headers["X-Payment-Status"] == "settlement_unknown"
    assert v2h.RAN == ran
    assert [c["path"] for c in fac.calls].count("settle") == 1


# --------------------------------------------------------------------------
# settlement_pending (@x402/evm 2.30.0): broadcast, receipt not awaited
# --------------------------------------------------------------------------

def _pending_answer(version, with_tx):
    """What @x402/evm 2.30.0 answers when waitForTransactionReceipt throws
    after writeContract broadcast (settlementPendingResponse)."""
    body = _answer(version, "settlement_pending")
    body["errorMessage"] = "timed out waiting for the receipt"
    if with_tx:
        body["transaction"] = "0x" + "cd" * 32
    return body


@pytest.mark.parametrize("site", sorted(SITES))
@pytest.mark.parametrize("version,status", [(1, 200), (2, 200), (2, 400)])
@pytest.mark.parametrize("with_tx", [True, False])
def test_settlement_pending_is_an_unknown_outcome(gw, site, version, status, with_tx):
    client, fac = gw("1,2")
    offer = _offer(client)
    route = SITES[site]
    fac.settle_status, fac.settle = 500, {"oops": True}
    reference = _send(client, route, pay(version, offer, nonce=nonce_hex("0e")))
    assert reference.status_code == 502, reference.text

    fac.settle_status, fac.settle = status, _pending_answer(version, with_tx)
    key = {"Idempotency-Key": f"k-pending-{site}-{version}-{status}-{with_tx}"}
    before, audit = _counts(version), _audit_lines()
    r = _send(client, route, {**pay(version, offer, nonce=nonce_hex("0a")), **key})
    assert r.status_code == 502, r.text
    assert r.headers["X-Payment-Mode"] == "failed"
    assert r.headers["X-Payment-Status"] == "settlement_unknown"
    assert receipt_header(version) not in r.headers and other_receipt_header(version) not in r.headers
    assert "settlement_pending" not in r.text and "cd" * 32 not in r.text
    assert _unknown_body(r) == _unknown_body(reference)
    assert sorted(k for k in r.headers if k != "content-length") == \
        sorted(k for k in reference.headers if k != "content-length")
    assert _moved(before, _counts(version)) == {"error": 1}
    _assert_unknown_audited(_new_audit(audit), "settlement_pending", nonce_hex("0a"), version,
                            TX_HASH if with_tx else None)
    expected_kind = st.BEFORE_WORK if site == "before_work" else st.AFTER_WORK
    assert st.outcome_unknown.kind(_key(nonce_hex("0a"))) == expected_kind
    # The Idempotency-Key stays taken: a new payment under it is not settled.
    fac.settle_status, fac.settle = 200, None
    settles = [c["path"] for c in fac.calls].count("settle")
    again = _send(client, route, {**pay(version, offer, nonce=nonce_hex("0b")), **key})
    assert again.status_code == 409, again.text
    assert again.json()["detail"]["code"] == "IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN"
    assert [c["path"] for c in fac.calls].count("settle") == settles


# --------------------------------------------------------------------------
# The allowlist at both sites: anything not a listed pre-broadcast code is unknown
# --------------------------------------------------------------------------

UNKNOWN_ANSWERS = {
    # name: (errorReason or "__none__", transaction, the reason the audit names)
    "rpc_error_text": (RPC_ERROR, "", RPC_ERROR),
    "unverified_code": ("settle_failed", "", "settle_failed"),
    "missing_reason": ("__none__", "", "unknown"),
    "empty_reason": ("", "", "unknown"),
    "invalid_transaction_state_with_hash": ("invalid_transaction_state", TX_HASH,
                                            "invalid_transaction_state"),
    "definite_code_with_hash": ("insufficient_funds", TX_HASH, "insufficient_funds"),
}


@pytest.mark.parametrize("site", sorted(SITES))
@pytest.mark.parametrize("version,status", [(1, 200), (2, 200), (2, 400)])
@pytest.mark.parametrize("case", sorted(UNKNOWN_ANSWERS))
def test_an_answer_outside_the_allowlist_is_an_unknown_outcome(gw, site, version, status, case):
    reason, transaction, audited = UNKNOWN_ANSWERS[case]
    client, fac = gw("1,2")
    offer = _offer(client)
    route = SITES[site]
    fac.settle_status, fac.settle = 500, {"oops": True}
    reference = _send(client, route, pay(version, offer, nonce=nonce_hex("0e")))
    assert reference.status_code == 502, reference.text

    answer = _answer(version, reason)
    answer["transaction"] = transaction
    fac.settle_status, fac.settle = status, answer
    key = {"Idempotency-Key": f"k-allow-{site}-{version}-{status}-{case}"}
    before, audit = _counts(version), _audit_lines()
    r = _send(client, route, {**pay(version, offer, nonce=nonce_hex("0c")), **key})
    assert r.status_code == 502, r.text
    assert r.headers["X-Payment-Mode"] == "failed"
    assert r.headers["X-Payment-Status"] == "settlement_unknown"
    assert receipt_header(version) not in r.headers and other_receipt_header(version) not in r.headers
    assert "eth_sendRawTransaction" not in r.text and "cd" * 32 not in r.text
    assert _unknown_body(r) == _unknown_body(reference)
    assert sorted(k for k in r.headers if k != "content-length") == \
        sorted(k for k in reference.headers if k != "content-length")
    assert _moved(before, _counts(version)) == {"error": 1}
    _assert_unknown_audited(_new_audit(audit), audited, nonce_hex("0c"), version,
                            TX_HASH if transaction == TX_HASH else None)
    expected_kind = st.BEFORE_WORK if site == "before_work" else st.AFTER_WORK
    assert st.outcome_unknown.kind(_key(nonce_hex("0c"))) == expected_kind
    fac.settle_status, fac.settle = 200, None
    settles = [c["path"] for c in fac.calls].count("settle")
    again = _send(client, route, {**pay(version, offer, nonce=nonce_hex("0d")), **key})
    assert again.status_code == 409, again.text
    assert again.json()["detail"]["code"] == "IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN"
    assert [c["path"] for c in fac.calls].count("settle") == settles


@pytest.mark.parametrize("site", sorted(SITES))
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("code", DEFINITE_CODES)
def test_every_listed_code_without_a_hash_is_a_refusal(gw, site, version, code):
    client, fac = gw("1,2")
    offer = _offer(client)
    route = SITES[site]
    fac.settle = _answer(version, code)
    key = {"Idempotency-Key": f"k-definite-{site}-{version}-{code}"}
    before, audit = _counts(version), _audit_lines()
    r = _send(client, route, {**pay(version, offer, nonce=nonce_hex("0f")), **key})
    assert r.status_code == 402, r.text
    assert r.json()["code"] == "PAYMENT_SETTLEMENT_FAILED"
    assert code in r.json()["message"]
    assert "X-Payment-Status" not in r.headers
    assert _moved(before, _counts(version)) == {"refused": 1}
    events = _new_audit(audit)
    assert [e["data"]["error_reason"] for e in events if e["event_type"] == "payment_settled"] == [code]
    assert [e for e in events if e["event_type"] == "payment_failed"] == []
    assert st.outcome_unknown.kind(_key(nonce_hex("0f"))) is None
    # The key was freed: a new payment under it is a new, paid attempt.
    fac.settle = None
    assert _send(client, route, {**pay(version, offer, nonce=nonce_hex("10")), **key}).status_code == 200


# --------------------------------------------------------------------------
# Transaction hints in private logs only (#667)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("site", sorted(SITES))
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("shape", ["valid", "malformed", "missing"])
def test_unknown_transaction_failed_hash_is_private(gw, caplog, site, version, shape):
    client, fac = gw("1,2")
    offer = _offer(client)
    route = SITES[site]
    answer = _answer(version, "transaction_failed")
    invalid_marker = "BAD-TRANSACTION-HASH"
    if shape == "valid":
        answer["transaction"] = TX_HASH
    elif shape == "malformed":
        answer["transaction"] = f"{TX_HASH}\r\n{invalid_marker}"
    else:
        answer.pop("transaction")
    fac.settle = answer
    audit = _audit_lines()
    key = {"Idempotency-Key": f"k-hash-{site}-{version}-{shape}"}
    r = _send(client, route, {**pay(version, offer, nonce=nonce_hex("11")), **key})
    assert r.status_code == 502, r.text
    assert r.headers["X-Payment-Status"] == "settlement_unknown"
    assert receipt_header(version) not in r.headers and other_receipt_header(version) not in r.headers
    assert TX_HASH not in r.text and TX_HASH not in repr(r.headers)
    assert invalid_marker not in r.text and invalid_marker not in repr(r.headers)
    events = _new_audit(audit)
    failures = [e["data"] for e in events if e["event_type"] == "payment_failed"]
    assert len(failures) == 1
    assert failures[0]["stage"] == "settle"
    if shape == "valid":
        assert failures[0]["transaction_hash"] == TX_HASH
        assert f"tx={TX_HASH}" in caplog.text
    else:
        assert "transaction_hash" not in failures[0]
        assert TX_HASH not in caplog.text and invalid_marker not in caplog.text
    assert not [e for e in events if e["event_type"] == "payment_settled"]
    settles = [c["path"] for c in fac.calls].count("settle")
    fac.settle = None
    retry = _send(client, route, {**pay(version, offer, nonce=nonce_hex("12")), **key})
    assert retry.status_code == 409, retry.text
    assert retry.json()["detail"]["code"] == "IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN"
    assert [c["path"] for c in fac.calls].count("settle") == settles


# --------------------------------------------------------------------------
# An already-unknown authorization answered transaction_failed again
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version", VERSIONS)
def test_retry_answered_transaction_failed_again_is_unknown_again(gw, version):
    """The retry's own transfer may have been sent too: 502 again, the entry
    stays, never a 409 that treats it as a refusal."""
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _answer(version, "invalid_exact_evm_transaction_failed")
    headers = pay(version, offer, nonce=nonce_hex("08"))
    assert _send(client, BEFORE, headers).status_code == 502
    before, audit = _counts(version), _audit_lines()
    r = _send(client, BEFORE, headers)
    assert r.status_code == 502, r.text
    assert r.json()["detail"]["code"] == "PAYMENT_SETTLEMENT_UNAVAILABLE"
    assert r.headers["X-Payment-Status"] == "settlement_unknown"
    assert _moved(before, _counts(version)) == {"error": 1}
    _assert_unknown_audited(_new_audit(audit), "invalid_exact_evm_transaction_failed",
                            nonce_hex("08"), version)
    assert st.outcome_unknown.kind(_key(nonce_hex("08"))) == st.BEFORE_WORK
    assert v2h.RAN == []


@pytest.mark.parametrize("version", VERSIONS)
def test_retry_on_a_fallback_route_answered_transaction_failed_is_unknown_after_the_work(gw, version):
    """A before-the-work unknown outcome, then the same authorization on a route
    the middleware settles: answered transaction_failed again, it is the
    fallback's unknown outcome, and the entry becomes after_work."""
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _answer(version, "transaction_failed")
    headers = pay(version, offer, nonce=nonce_hex("09"))
    assert _send(client, BEFORE, headers).status_code == 502
    before = _counts(version)
    r = _send(client, AFTER, headers)
    assert r.status_code == 502, r.text
    assert r.json()["code"] == "PAYMENT_SETTLEMENT_UNKNOWN"
    assert _moved(before, _counts(version)) == {"error": 1}
    assert st.outcome_unknown.kind(_key(nonce_hex("09"))) == st.AFTER_WORK


# --------------------------------------------------------------------------
# Idempotency-Key: an unknown outcome is not a definite failure
# --------------------------------------------------------------------------

@pytest.mark.parametrize("site", sorted(SITES))
@pytest.mark.parametrize("version", VERSIONS)
def test_idempotency_key_stays_taken_after_an_unknown_reason(gw, site, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    route = SITES[site]
    key = {"Idempotency-Key": f"k-660-{site}-{version}"}
    fac.settle = _answer(version, "transaction_failed")
    assert _send(client, route, {**pay(version, offer, nonce=nonce_hex("06")), **key}).status_code == 502
    fac.settle = None
    settles = [c["path"] for c in fac.calls].count("settle")
    r = _send(client, route, {**pay(version, offer, nonce=nonce_hex("07")), **key})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN"
    assert [c["path"] for c in fac.calls].count("settle") == settles     # not charged again


# --------------------------------------------------------------------------
# Definite refusals: byte for byte as before #660
# --------------------------------------------------------------------------

# Reasons on the allowlist (definite without a transaction hash). Free text,
# unverified codes and a missing reason left this golden for the
# unknown-outcome tests above when the allowlist was adopted.
DEFINITE = {
    "insufficient_funds": "insufficient_funds",
    "nonce_already_used": "invalid_exact_evm_nonce_already_used",
    "valid_before_expired": "invalid_exact_evm_payload_authorization_valid_before",
    "payload_signature": "invalid_exact_evm_payload_signature",
    "simulation_failed": "invalid_exact_evm_transaction_simulation_failed",
    "invalid_transaction_state": "invalid_transaction_state",
}


def _record(client, r, before, audit, version, nonce):
    """Everything a refusal leaves behind: the answer, the metric, whether the
    handler ran, the audit records, and the outcome-unknown registry entry."""
    return {
        "status": r.status_code,
        "body": r.text,
        "headers": sorted([k, v] for k, v in r.headers.items()),
        "metric": _moved(before, _counts(version)),
        "ran": list(v2h.RAN),
        "audit": _new_audit(audit),
        "registry": st.outcome_unknown.kind(_key(nonce)),
    }


def _capture(gw):
    out = {"definite": {}, "refused_after_unknown": {}}
    n = 0x10

    def nonce():
        nonlocal n
        n += 1
        return nonce_hex(f"{n - 1:02x}")

    for version in VERSIONS:
        for site, route in sorted(SITES.items()):
            for name, reason in sorted(DEFINITE.items()):
                for status in ([200] if version == 1 else [200, 400]):
                    client, fac = gw("1,2")
                    offer = _offer(client)
                    fac.settle_status, fac.settle = status, _answer(version, reason)
                    key = {"Idempotency-Key": f"golden-{version}-{site}-{name}-{status}"}
                    first = nonce()
                    before, audit = _counts(version), _audit_lines()
                    r = _send(client, route, {**pay(version, offer, nonce=first), **key})
                    rec = _record(client, r, before, audit, version, first)
                    # The Idempotency-Key afterwards: a new payment under the
                    # same key, which the facilitator now settles.
                    fac.settle_status, fac.settle = 200, None
                    retry = _send(client, route, {**pay(version, offer, nonce=nonce()), **key})
                    rec["idempotency_retry_status"] = retry.status_code
                    out["definite"][f"v{version}/{site}/{name}/{status}"] = rec
            # A definite refusal of an authorization whose earlier outcome is
            # unknown (first a facilitator exception before the work).
            for name in ("nonce_already_used", "invalid_transaction_state"):
                client, fac = gw("1,2")
                offer = _offer(client)
                first = nonce()
                headers = pay(version, offer, nonce=first)
                fac.settle_status, fac.settle = 500, {"oops": True}
                assert _send(client, BEFORE, headers).status_code == 502
                fac.settle_status, fac.settle = 200, _answer(version, DEFINITE[name])
                before, audit = _counts(version), _audit_lines()
                r = _send(client, route, headers)
                out["refused_after_unknown"][f"v{version}/{site}/{name}"] = _record(
                    client, r, before, audit, version, first)
    return out


def test_definite_refusals_match_the_golden(gw):
    """Captured on the code before #660 (app/ of origin/dev), never edited by hand."""
    got = _capture(gw)
    if REGENERATE:
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
    expected = json.loads(GOLDEN.read_text())
    assert sorted(got) == sorted(expected)
    for section in expected:
        assert sorted(got[section]) == sorted(expected[section]), section
        for key in expected[section]:
            assert got[section][key] == expected[section][key], f"{section} {key} differs from the golden"
    # Sanity: the golden really holds what it claims to.
    for rec in expected["definite"].values():
        assert rec["metric"] == {"refused": 1}
        assert rec["registry"] is None                     # no outcome-unknown entry left
        assert rec["idempotency_retry_status"] == 200      # the key was freed
        settled = [e for e in rec["audit"] if e["event_type"] == "payment_settled"]
        assert len(settled) == 1 and settled[0]["data"]["success"] is False
    for rec in expected["refused_after_unknown"].values():
        assert rec["metric"] == {"refused_after_unknown": 1}
        assert rec["status"] == 409 and rec["registry"] is not None
