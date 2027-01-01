"""The Base RPC's own error text stays out of the log and /health (#711).

The Base ETH balance read raised Exception(f"RPC error: {result['error']}")
with the JSON-RPC error object the RPC server answered, and the caller logs
it through exc_text(), which keeps a plain Exception's message. The deploy
job prints the container log into its public log, and that text is the
server's: unbounded, and it can quote the request, name the provider host or
carry a key. The log line now names an RPC error and its integer code only.
An answer whose "result" is not a hex quantity was quoted the same way, by
int()'s ValueError, and is now described without it.

Each case answers the real read through a fake transport and follows the
answer to every place that turns it into text: the error log line, the
/health body and the metrics poll (its debug log and gauge labels).
"""
import json
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from prometheus_client import REGISTRY

from app.core.config import settings
from app.services import health_snapshot, metrics
from app.x402 import base_balance

MARKER = "RPCLEAKMARK711"
PAY_TO = "0x" + "1" * 40
RPC_URL = "http://base-rpc.invalid/"
NODE = {"healthy": True, "network_availability": "Available", "warnings": []}
GNOSIS = {
    "can_accept": True, "wallet_address": "0xBee", "chequebook_address": "0xCheque",
    "xbzz_ok": True, "xdai_ok": True, "chequebook_ok": True,
    "balances": {"xbzz": {}, "xdai": {}, "chequebook": {}}, "warnings": [], "errors": [],
}

# (id, the "error" member of the RPC answer, the code the log line names or None)
ERRORS = [
    ("int_code", {"code": -32000, "message": f"header not found {MARKER}"}, -32000),
    ("positive_code", {"code": 3, "message": f"execution reverted {MARKER}", "data": MARKER}, 3),
    ("missing_code", {"message": MARKER}, None),
    ("string_code", {"code": f"-32000 {MARKER}", "message": MARKER}, None),
    ("float_code", {"code": -32000.5, "message": MARKER}, None),
    ("bool_code", {"code": True, "message": MARKER}, None),
    ("huge_code", {"code": 10 ** 40, "message": MARKER}, None),
    ("max_int32_code", {"code": 2 ** 31 - 1, "message": MARKER}, 2 ** 31 - 1),
    ("min_int32_code", {"code": -2 ** 31, "message": MARKER}, -2 ** 31),
    ("above_int32_code", {"code": 2 ** 31, "message": MARKER}, None),
    ("below_int32_code", {"code": -2 ** 31 - 1, "message": MARKER}, None),
    ("huge_message", {"code": -32603, "message": (MARKER + " ") * 50_000}, -32603),
    ("nested_message", {"code": -32000, "message": {"inner": MARKER}}, -32000),
    ("string_error", f"rate limited {MARKER}", None),
    ("list_error", [MARKER, {"code": -32000}], None),
    ("null_error", None, None),
]


@pytest.fixture(autouse=True)
def _rpc(monkeypatch):
    base_balance.clear_balance_cache()
    monkeypatch.setattr(settings, "X402_PAY_TO_ADDRESS", PAY_TO)
    monkeypatch.setattr(settings, "BASE_RPC_URL", RPC_URL)
    yield
    base_balance.clear_balance_cache()


def _answer(monkeypatch, body=None, raw=None):
    """Answer the balance read's POST with this JSON body, or these raw bytes."""
    content = raw if raw is not None else json.dumps(body).encode()

    def handler(request):
        return httpx2.Response(200, content=content,
                               headers={"content-type": "application/json"})
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    monkeypatch.setattr(base_balance, "get_client", lambda: client)
    return client


def _health(monkeypatch, base_eth):
    from app.main import build_health_response
    monkeypatch.setattr(settings, "X402_ENABLED", True)
    snap = health_snapshot.HealthSnapshot(node=dict(NODE), gnosis=dict(GNOSIS), base_eth=base_eth,
                                          x402=True, taken_at=time.monotonic())
    return build_health_response(snap)


def _failure_line(caplog):
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("Failed to check Base ETH balance")]
    assert len(lines) == 1, [r.getMessage()[:300] for r in caplog.records]
    return lines[0]


@pytest.mark.parametrize("error,code", [e[1:] for e in ERRORS], ids=[e[0] for e in ERRORS])
@pytest.mark.asyncio
async def test_rpc_error_text_is_not_logged_or_shown(monkeypatch, caplog, error, code):
    client = _answer(monkeypatch, {"jsonrpc": "2.0", "id": 1, "error": error})
    caplog.set_level(logging.DEBUG)
    try:
        result = await base_balance.check_base_eth_balance()
    finally:
        await client.aclose()

    assert result["fetched"] is False
    line = _failure_line(caplog)
    assert "RPC error" in line
    if code is None:
        assert "code" not in line
    else:
        assert f"code {code}" in line
    assert len(line) < 200
    assert MARKER not in caplog.text

    # The read's own warning (the exception class only, #549) and /health.
    assert MARKER not in json.dumps(result)
    body = _health(monkeypatch, result)
    assert MARKER not in json.dumps(body)
    assert body["status"] == "ok"
    assert body["x402"]["base_wallet"]["fetched"] is False


@pytest.mark.parametrize("value", [f"0xZZ{MARKER}", f"not hex {MARKER}", {"v": MARKER}, [MARKER], None, 12,
                                   # a uint256 has at most 64 hex digits; no digits; a trailing newline
                                   "0x" + "f" * 65, "0x", "0x1\n"])
@pytest.mark.asyncio
async def test_bad_result_text_is_not_logged_or_shown(monkeypatch, caplog, value):
    client = _answer(monkeypatch, {"jsonrpc": "2.0", "id": 1, "result": value})
    caplog.set_level(logging.DEBUG)
    try:
        result = await base_balance.check_base_eth_balance()
    finally:
        await client.aclose()

    assert result["fetched"] is False
    line = _failure_line(caplog)
    assert "Invalid RPC response" in line
    assert MARKER not in caplog.text
    assert MARKER not in json.dumps(result)
    assert MARKER not in json.dumps(_health(monkeypatch, result))


@pytest.mark.parametrize("body", [f"error {MARKER}", [{"error": MARKER}], {"id": 1, "note": MARKER}],
                         ids=["string_body", "list_body", "no_result"])
@pytest.mark.asyncio
async def test_odd_answer_shape_text_is_not_logged(monkeypatch, caplog, body):
    client = _answer(monkeypatch, body)
    caplog.set_level(logging.DEBUG)
    try:
        result = await base_balance.check_base_eth_balance()
    finally:
        await client.aclose()

    assert result["fetched"] is False
    assert "Invalid RPC response" in _failure_line(caplog)
    assert MARKER not in caplog.text


# The BOM makes json decoding read UTF-16; an odd length makes that a
# UnicodeDecodeError ("can't decode byte 0x21 ... truncated data").
@pytest.mark.parametrize("raw", [b"\xff\xfe" + MARKER.encode() + b"!", f"<html>{MARKER}</html>".encode()],
                         ids=["utf16_guess", "html"])
@pytest.mark.asyncio
async def test_body_that_is_not_json_is_not_quoted(monkeypatch, caplog, raw):
    """json decoding guesses UTF-16 from a BOM, and its UnicodeDecodeError
    quotes a server byte; a parse error can quote the body. Neither is logged."""
    client = _answer(monkeypatch, raw=raw)
    caplog.set_level(logging.DEBUG)
    try:
        result = await base_balance.check_base_eth_balance()
    finally:
        await client.aclose()

    assert result["fetched"] is False
    assert _failure_line(caplog).endswith("Exception: Invalid RPC response: not JSON")
    assert MARKER not in caplog.text
    assert MARKER not in json.dumps(result)
    assert MARKER not in json.dumps(_health(monkeypatch, result))


@pytest.mark.asyncio
async def test_valid_answer_still_reads_the_balance(monkeypatch):
    client = _answer(monkeypatch, {"jsonrpc": "2.0", "id": 1, "result": hex(2 * 10 ** 16)})
    try:
        result = await base_balance.check_base_eth_balance()
    finally:
        await client.aclose()
    assert result["fetched"] is True
    assert result["balance_wei"] == 2 * 10 ** 16


@pytest.mark.asyncio
async def test_metrics_poll_keeps_rpc_error_text_out(monkeypatch, caplog):
    """The metrics poll reads the same balance: no marker in its log or labels."""
    client = _answer(monkeypatch, {"jsonrpc": "2.0", "id": 1,
                                   "error": {"code": -32000, "message": MARKER}})
    s = MagicMock()
    s.X402_ENABLED = True
    caplog.set_level(logging.DEBUG)
    try:
        with patch("app.services.metrics.settings", s), \
             patch("app.x402.preflight.get_wallet_info", new_callable=AsyncMock, return_value=None), \
             patch("app.x402.preflight.get_chequebook_info", new_callable=AsyncMock, return_value=None):
            await metrics.update_balance_metrics()
    finally:
        await client.aclose()

    assert REGISTRY.get_sample_value("gateway_balance_check_ok", {"check": "base_eth"}) == 0.0
    assert "code -32000" in _failure_line(caplog)
    assert MARKER not in caplog.text
    for family in REGISTRY.collect():
        for sample in family.samples:
            assert all(MARKER not in str(v) for v in sample.labels.values())
