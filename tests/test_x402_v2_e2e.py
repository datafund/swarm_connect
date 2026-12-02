"""End to end: a recorded @x402/evm v2 payment, through the real app.main (#607).

The payment is tests/fixtures/x402_v2/ts_payment_signature.b64, made by
@x402/evm 2.30.0's x402Client for the fixture offer (payment_required.json):
exact, eip155:84532, Base Sepolia USDC, amount 20000, payTo
0x0000000000000000000000000000000000000001, maxTimeoutSeconds 300, extra
{"name": "USDC", "version": "2"}. It is sent unchanged. It is not rebuilt:
the gateway is configured so that its own offer for POST /api/v1/stamps/ is
exactly that offer (X402_NETWORK=base-sepolia, X402_PAY_TO_ADDRESS the
fixture's placeholder, the price $0.02). If the gateway's offer for these
settings ever changes (another field, other token metadata), the payment must
be signed again for the new offer: regenerate the fixtures as
tests/fixtures/x402_v2/README.md says, from the gateway's PAYMENT-REQUIRED.

The date does not matter. The fixture's validBefore is a fixed time set
when it was recorded, and the gateway checks the validity window itself
(#646, app.x402.dependency._authorization_window_refusal, which reads the
clock through dependency._now). The driver sets that clock to the payment's
signing time (validBefore minus maxTimeoutSeconds), so the payment is as
fresh as when it was recorded. A test below pins that the window is read in
that one place only and that the driver sets the clock, so another clock or
another window check would fail it loudly rather than make this test depend
on the date.

The real app is built in a subprocess (tests/x402_v2_e2e_driver.py), because
app.main attaches the payment dependencies at import time. Only the
facilitator (at the HTTP layer), Bee and the price are replaced.
"""
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures" / "x402_v2"
SIGNED = json.loads(base64.b64decode((FIXTURES / "ts_payment_signature.b64").read_text().strip()))
OFFER = json.loads((FIXTURES / "payment_required.json").read_text())["accepts"][0]
PAY_TO = OFFER["payTo"]


@pytest.fixture(scope="module")
def run():
    env = {**os.environ, "X402_ENABLED": "true", "X402_PROTOCOL_VERSIONS": "1,2",
           "X402_NETWORK": "base-sepolia", "X402_PAY_TO_ADDRESS": PAY_TO,
           "X402_FREE_TIER_ENABLED": "false", "RATE_LIMIT_ENABLED": "false",
           "STAMP_POOL_ENABLED": "false", "METRICS_ENABLED": "false",
           "TRUSTED_PROXY_HOPS": "0", "SWARM_BEE_API_URL": "http://localhost:1"}
    out = subprocess.run([sys.executable, "-m", "tests.x402_v2_e2e_driver"], cwd=REPO,
                         env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def _typed(obj):
    """The fixture payment as the gateway forwards it: the typed dump, by alias,
    without None fields (the recorded payment has none) and in model order."""
    return {
        "x402Version": 2,
        "resource": SIGNED["resource"],
        "accepted": {k: OFFER[k] for k in ("scheme", "network", "asset", "amount", "payTo",
                                            "maxTimeoutSeconds", "extra")},
        "payload": {"signature": SIGNED["payload"]["signature"],
                    "authorization": SIGNED["payload"]["authorization"]},
    }


def test_the_gateway_offer_is_the_one_the_fixture_signed(run):
    offer = run["offer"]
    assert offer["status"] == 402
    v1 = offer["body"]["accepts"][0]
    assert (v1["network"], v1["asset"], v1["maxAmountRequired"], v1["payTo"], v1["maxTimeoutSeconds"],
            v1["extra"]) == ("base-sepolia", OFFER["asset"], OFFER["amount"], OFFER["payTo"],
                             OFFER["maxTimeoutSeconds"], OFFER["extra"])
    assert SIGNED["accepted"] == OFFER


def test_the_advertised_header_is_the_offer_the_fixture_signed(run):
    """PAYMENT-REQUIRED (#608) is what @x402/evm signs from: its offer must be
    exactly the one the recorded payment was made for, and it must read the
    way @x402/core read the gateway's header when the fixtures were recorded
    (ts_decoded_gateway_payment_required.json)."""
    from app.x402 import codec_v2
    value = run["offer"]["headers"]["payment-required"]
    decoded = codec_v2.decode_payment_required(value).model_dump(mode="json", by_alias=True,
                                                                 exclude_none=True)
    plain = json.loads(base64.b64decode(value, validate=True))      # decodePaymentRequiredHeader
    assert decoded == plain
    assert plain["x402Version"] == 2
    assert plain["accepts"] == [OFFER] == [SIGNED["accepted"]]
    recorded = json.loads((FIXTURES / "ts_decoded_gateway_payment_required.json").read_text())
    assert plain["accepts"] == recorded["clientParsed"]["accepts"]
    assert recorded["paymentAccepted"] == OFFER
    assert plain["resource"] == recorded["paymentResource"] == SIGNED["resource"]
    # The v1 body is unchanged beside it (D2).
    body = run["offer"]["body"]
    assert body["x402Version"] == 1 and plain["error"] == body["error"]


def test_recorded_v2_payment_is_verified_settled_and_delivered(run):
    first = run["first"]
    assert first["status"] == 201, first
    assert first["body"]["batchID"] == "f" * 64
    assert first["headers"]["x-payment-mode"] == "paid"
    assert "x-payment-response" not in first["headers"]
    receipt = json.loads(base64.b64decode(first["headers"]["payment-response"]))
    assert receipt == {"success": True, "transaction": "0x" + "00" * 32, "network": "eip155:84532",
                       "payer": SIGNED["payload"]["authorization"]["from"], "amount": OFFER["amount"]}


def test_exact_verify_and_settle_bodies(run):
    expected = {
        "x402Version": 2,
        "paymentPayload": _typed(SIGNED),
        "paymentRequirements": OFFER,
    }
    assert [c["path"] for c in run["calls"]][:2] == ["verify", "settle"]
    for call in run["calls"][:2]:
        assert call["body"] == expected
        # Key order too: what the typed models dump, compact.
        assert list(call["body"]["paymentPayload"]) == ["x402Version", "resource", "accepted", "payload"]
        assert list(call["body"]["paymentRequirements"]) == ["scheme", "network", "asset", "amount", "payTo",
                                                             "maxTimeoutSeconds", "extra"]


def test_the_same_signature_again_is_refused_unpaid(run):
    second = run["second"]
    assert second["status"] == 402
    assert "already been used" in second["body"]["error"]
    assert [c["path"] for c in run["calls"]] == ["verify", "settle", "verify"]


def test_the_gateway_checks_no_validity_window_itself():
    """Why the recorded validBefore cannot make this test depend on the date.

    Before #646 this pinned that no code in app/ read the window at all. The
    gateway now checks it in one function, on the clock dependency._now; the
    driver fixes that clock to the recorded payment's signing time. Pinned:
    no other code reads the window, the check reads no other clock, and the
    driver patches that clock to the signing time. (The name is kept so the
    history of this pin stays findable.)"""
    import ast
    hits = []
    for path in (REPO / "app").rglob("*.py"):
        text = path.read_text()
        for name in ("valid_before", "validBefore", "valid_after", "validAfter"):
            for line in text.splitlines():
                if name in line and not path.name.startswith("models_v"):
                    hits.append((path.name, line.strip()))
    code_hits = [(f, line) for f, line in hits
                 if not ("validBefore" in line and ("wait" in line or "passed" in line))]
    # Every other mention is advice text to clients; code reads it only in the window check.
    source = (REPO / "app" / "x402" / "dependency.py").read_text()
    tree = ast.parse(source)
    check = next(n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == "_authorization_window_refusal")
    check_src = ast.get_source_segment(source, check)
    now_doc = ast.get_docstring(next(n for n in ast.walk(tree)
                                     if isinstance(n, ast.FunctionDef) and n.name == "_now"))
    for f, line in code_hits:
        assert f == "dependency.py", (f, line)
        assert line in check_src or line.startswith("#") or line.strip('"') == now_doc, line
    assert "_now()" in check_src and "time.time" not in check_src
    assert any(f == "dependency.py" for f, _ in code_hits)
    driver = (REPO / "tests" / "x402_v2_e2e_driver.py").read_text()
    assert 'patch("app.x402.dependency._now", return_value=SIGNED_AT)' in driver
    assert 'SIGNED_AT = int(_SIGNED["payload"]["authorization"]["validBefore"]) - ' \
           'int(_SIGNED["accepted"]["maxTimeoutSeconds"])' in driver
