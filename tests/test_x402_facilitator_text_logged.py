"""Facilitator text reaches the log escaped and cut, on one line (#649).

The facilitator controls its verify answer's invalidReason and payer, its
settle answer's errorReason, and, for an answer the gateway cannot parse, the
input that pydantic quotes in the ValidationError text. All of it used to be
logged as it came: a probe got CR/LF into the log lines (forging extra
lines), and bidi controls and 20,000-character values were logged in full.

Every x402 log line that carries such text now writes it through
app.core.log_text.one_line: printable ASCII, at most 200 characters, with
" ...[N more characters]" when cut. Driven in both x402 versions through the
harness of tests/test_x402_v2_accept.py (its routers mount
Depends(require_x402_payment) themselves), on both settle paths.

The audit records get the same escaping with a longer cut (#741): the
facilitator text in error_reason and in the reason of payment_failed and
outcome-unknown records is one_line(value, limit=2000), unquoted. Machine
codes are unchanged, and the nonce, payer and transaction keep their own
fields, never cut.
"""
import logging

import pytest

from app.core.log_text import one_line
from tests.test_x402_v2_accept import FALLBACK, _offer, gw  # noqa: F401 (gw is a fixture)
from tests.x402_v2_builders import PAYER, nonce_hex, pay

MAIN = ("POST", "/api/v1/stamps/")
VERSIONS = [1, 2]
BIDI = "\u202e\u2066\u2067\u2068\u2069\u202a\u202b\u202c\u202d\u200e\u200f"
FORGED = "INFO:app.x402.dependency:x402: Payment verified for payer 0xforged"
# CR/LF that would start a forged line, bidi controls, and 20,000 characters.
EVIL = "bad\r\n" + FORGED + "\n" + BIDI + "gnp.exe" + "A" * 20_000
# A definite settle refusal: surrounding whitespace is stripped before the
# code is matched (settle_refusal_is_definite), so CR/LF can come with it.
# At most 256 characters, or it is not definite.
DEFINITE = "insufficient_funds" + "\r\n" + " " * 230
NETWORK = {1: "base-sepolia", 2: "eip155:84532"}


def _send(client, route, headers):
    return client.request(route[0], route[1], headers=headers)


def _messages(caplog):
    return [rec.getMessage() for rec in caplog.records if rec.name.startswith("app.")]


def _assert_safe(caplog, needle):
    """Every app log line is one line of printable ASCII text without bidi
    controls, none carries the facilitator text raw or in full, and one shows
    its escaped start, cut."""
    messages = _messages(caplog)
    for m in messages:
        assert "\r" not in m and "\n" not in m, m[:300]
        assert not any(c in m for c in BIDI), m[:300]
        assert "A" * 201 not in m and " " * 201 not in m, m[:300]
        assert len(m) < 1000, m[:300]
    hits = [m for m in messages if needle in m]
    assert hits, messages
    assert any("more characters]" in m for m in hits), hits
    return hits


def _settle_refusal(version, reason):
    return {"success": False, "errorReason": reason, "transaction": "", "network": NETWORK[version],
            "payer": PAYER}


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG, logger="app")
    return caplog


# --- verify ------------------------------------------------------------------

@pytest.mark.parametrize("version", VERSIONS)
def test_verify_invalid_reason_is_escaped(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": False, "invalidReason": EVIL, "payer": PAYER}
    r = _send(client, MAIN, pay(version, offer))
    assert r.status_code == 402, r.text
    hits = _assert_safe(logs, "verification failed")
    assert any("'bad\\r\\nINFO:app.x402.dependency:" in m for m in hits), hits


@pytest.mark.parametrize("version", VERSIONS)
def test_payer_not_an_address_is_escaped(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": True, "payer": EVIL}
    r = _send(client, MAIN, pay(version, offer))
    assert r.status_code == 402, r.text
    assert "payer is not a valid address" in r.text
    hits = _assert_safe(logs, "payer that is not an address")
    assert any("\\u202e\\u2066" in m for m in hits), hits


@pytest.mark.parametrize("version", VERSIONS)
def test_unparseable_verify_answer_is_logged_on_one_line(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.verify = {"isValid": EVIL, "payer": PAYER}
    r = _send(client, MAIN, pay(version, offer))
    assert r.status_code == 502, r.text
    hits = _assert_safe(logs, "Facilitator verification failed")
    assert any("ValidationError" in m for m in hits), hits


# --- settle before the work (settle_payment) ----------------------------------

@pytest.mark.parametrize("version", VERSIONS)
def test_settle_free_text_unknown_outcome_is_escaped(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _settle_refusal(version, EVIL)
    r = _send(client, MAIN, pay(version, offer))
    assert r.status_code == 502, r.text
    _assert_safe(logs, "settlement before delivery answered")


@pytest.mark.parametrize("version", VERSIONS)
def test_settle_definite_refusal_is_escaped(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _settle_refusal(version, DEFINITE)
    r = _send(client, MAIN, pay(version, offer))
    assert r.status_code == 402, r.text
    hits = _assert_safe(logs, "settlement refused before delivery")
    assert any("insufficient_funds\\r\\n" in m for m in hits), hits


@pytest.mark.parametrize("version", VERSIONS)
def test_settle_refusal_after_unknown_outcome_is_escaped(gw, logs, version):
    from app.x402.settlement import BEFORE_WORK, outcome_unknown
    client, fac = gw("1,2")
    offer = _offer(client)
    nonce = nonce_hex("64")
    outcome_unknown.add((PAYER.lower(), nonce), BEFORE_WORK)
    fac.settle = _settle_refusal(version, DEFINITE)
    r = _send(client, MAIN, pay(version, offer, nonce=nonce))
    assert r.status_code == 409, r.text
    _assert_safe(logs, "earlier settlement outcome is unknown")


@pytest.mark.parametrize("version", VERSIONS)
def test_unparseable_settle_answer_is_logged_on_one_line(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = {"success": EVIL, "transaction": "", "network": NETWORK[version]}
    r = _send(client, MAIN, pay(version, offer))
    assert r.status_code == 502, r.text
    hits = _assert_safe(logs, "settlement error before delivery")
    assert any("ValidationError" in m for m in hits), hits


# --- settle after the work (the middleware fallback) --------------------------

@pytest.mark.parametrize("version", VERSIONS)
def test_fallback_free_text_unknown_outcome_is_escaped(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _settle_refusal(version, EVIL)
    r = _send(client, FALLBACK, pay(version, offer))
    assert r.status_code == 502, r.text
    _assert_safe(logs, "settlement failed after delivery")


@pytest.mark.parametrize("version", VERSIONS)
def test_fallback_definite_refusal_is_escaped(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = _settle_refusal(version, DEFINITE)
    r = _send(client, FALLBACK, pay(version, offer))
    assert r.status_code == 402, r.text
    hits = _assert_safe(logs, "settlement failed after delivery")
    assert any("insufficient_funds\\r\\n" in m for m in hits), hits


@pytest.mark.parametrize("version", VERSIONS)
def test_fallback_unparseable_settle_answer_is_logged_on_one_line(gw, logs, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    fac.settle = {"success": EVIL, "transaction": "", "network": NETWORK[version]}
    r = _send(client, FALLBACK, pay(version, offer))
    assert r.status_code == 502, r.text
    hits = _assert_safe(logs, "Payment settlement failed")
    assert any("ValidationError" in m for m in hits), hits


# --- the audit records: escaped, cut at 2000 (#741) ----------------------------

AUDIT_LIMIT = 2000
# The shape measured on staging (#576): 188 characters over five lines.
RAW = ('Missing or invalid parameters.\nDouble check you have provided the correct parameters.\n\n'
       'URL: https://sepolia.base.org\n'
       'Request body: {"method":"eth_sendRawTransaction","params":["0x02f8b1"]}')


def _new_audit_events(start):
    from app.x402.audit import read_audit_log
    everything = read_audit_log(max_entries=100000)          # most recent first
    return everything[:len(everything) - start]


def _audit_count():
    from app.x402.audit import read_audit_log
    return len(read_audit_log(max_entries=100000))


def _assert_audit_safe(events):
    for e in events:
        for v in e.get("data", {}).values():
            if isinstance(v, str):
                assert "\r" not in v and "\n" not in v, v[:200]
                assert not any(c in v for c in BIDI), v[:200]
                assert len(v) <= AUDIT_LIMIT + 200, len(v)


def test_definite_settle_reason_is_audited_escaped_and_whole(gw):
    client, fac = gw("1,2")
    offer = _offer(client)
    start = _audit_count()
    fac.settle = _settle_refusal(1, DEFINITE)
    assert _send(client, MAIN, pay(1, offer)).status_code == 402
    events = _new_audit_events(start)
    _assert_audit_safe(events)
    reasons = [e["data"].get("error_reason") for e in events if e["event_type"] == "payment_settled"]
    assert reasons == ["insufficient_funds\\r\\n" + " " * 230]


@pytest.mark.parametrize("route", [MAIN, FALLBACK], ids=["main", "fallback"])
@pytest.mark.parametrize("version", VERSIONS)
def test_twenty_thousand_character_reason_is_audited_cut_at_2000(gw, route, version):
    client, fac = gw("1,2")
    offer = _offer(client)
    start = _audit_count()
    fac.settle = _settle_refusal(version, EVIL)
    r = _send(client, route, pay(version, offer))
    assert r.status_code == 502, r.text
    events = _new_audit_events(start)
    _assert_audit_safe(events)
    failed = [e for e in events if e["event_type"] == "payment_failed"]
    assert len(failed) == 1, events
    reason = failed[0]["data"]["reason"]
    cut = one_line(EVIL, limit=AUDIT_LIMIT)
    assert cut.endswith(" more characters]") and len(cut.split(" ...[")[0]) <= AUDIT_LIMIT
    assert reason == f"facilitator reported {cut} (the transaction may have been sent)"
    assert reason.startswith("facilitator reported bad\\r\\nINFO:app.x402.dependency:")
    # The nonce and payer keep their own fields, whole.
    nonce = failed[0]["data"]["nonce"]
    assert nonce.startswith("0x") and len(nonce) == 66
    assert failed[0]["wallet_address"] == PAYER.lower()


@pytest.mark.parametrize("route", [MAIN, FALLBACK], ids=["main", "fallback"])
def test_real_shaped_multiline_reason_is_audited_whole_on_one_line(gw, route):
    client, fac = gw("1,2")
    offer = _offer(client)
    start = _audit_count()
    fac.settle = _settle_refusal(1, RAW)
    assert _send(client, route, pay(1, offer)).status_code == 502
    events = _new_audit_events(start)
    _assert_audit_safe(events)
    reason = [e for e in events if e["event_type"] == "payment_failed"][0]["data"]["reason"]
    assert reason == ("facilitator reported " + RAW.replace("\n", "\\n")
                      + " (the transaction may have been sent)")
    assert "more characters" not in reason


def test_outcome_unknown_retry_reason_is_audited_escaped(gw):
    """The 409 for a retry refused at verify records the facilitator's
    reason in its audit reason, escaped and cut the same way."""
    from app.x402.settlement import BEFORE_WORK, outcome_unknown
    client, fac = gw("1,2")
    offer = _offer(client)
    nonce = nonce_hex("74")
    outcome_unknown.add((PAYER.lower(), nonce), BEFORE_WORK)
    fac.verify = {"isValid": False, "invalidReason": EVIL, "payer": PAYER}
    start = _audit_count()
    r = _send(client, MAIN, pay(1, offer, nonce=nonce))
    assert r.status_code == 409, r.text
    events = _new_audit_events(start)
    _assert_audit_safe(events)
    reasons = [e["data"]["reason"] for e in events if e["data"].get("stage") == "outcome_unknown_retry"]
    assert reasons == [f"409 PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN at verify "
                       f"({one_line(EVIL, limit=AUDIT_LIMIT)})"]


def test_machine_code_reasons_are_audited_byte_identical(gw):
    client, fac = gw("1,2")
    offer = _offer(client)
    start = _audit_count()
    fac.settle = _settle_refusal(1, "insufficient_funds")
    assert _send(client, MAIN, pay(1, offer)).status_code == 402
    reasons = [e["data"].get("error_reason") for e in _new_audit_events(start)
               if e["event_type"] == "payment_settled"]
    assert reasons == ["insufficient_funds"]
