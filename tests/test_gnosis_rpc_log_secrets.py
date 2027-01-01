"""Gnosis RPC errors reach the log by type and status, not their text (#708).

The Gnosis chain client uses web3's HTTPProvider, which is built on requests,
not httpx2. str() of a requests HTTPError is "<status> <reason> for url:
<full URL>", and str() of a ConnectionError quotes the URL's path and query
("Max retries exceeded with url: /v1/<key>?apikey=<key>"). The URL is
GNOSIS_RPC_URL, so a provider key in it reached the container log, which the
deploy job prints into its public log. exc_text() now shortens requests and
web3 errors as it does httpx2 errors (#659), and the for-owner log sites and
the GnosisChainError messages built from an exception use it.
"""
import asyncio
import json
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests
from fastapi.testclient import TestClient
from web3._utils.encoding import FriendlyJsonSerde
from web3._utils.validation import validate_rpc_response_and_raise_if_error
from web3.exceptions import ContractLogicError, TimeExhausted, Web3RPCError

from app.api.endpoints import stamps_for_owner as ep
from app.core.config import settings
from app.services import gnosis_chain
from app.services.gnosis_chain import (
    GnosisChainClient, GnosisChainError, SignerStateUnavailable,
)
from app.services.http_client import exc_text
from tests.test_for_owner_paid_failures import _app, _post, fac, tracker  # noqa: F401
from tests.test_gnosis_chain import KEY, _Chain

PLANTED = "0123abcdKEY4567"  # a made-up provider key
MARKER = "LEAKMARK"          # stands for server-chosen text
RPC_URL = f"http://127.0.0.1:1/rpcpath/{PLANTED}?apikey={PLANTED}"


def _http_error(status=429):
    """A requests HTTPError as web3's raise_for_status() makes it."""
    response = requests.Response()
    response.status_code = status
    response.reason = f"{MARKER} reason"
    response.url = RPC_URL
    try:
        response.raise_for_status()
    except requests.HTTPError as e:
        return e
    raise AssertionError("raise_for_status did not raise")


_CONNECTION_ERROR = []


def _connection_error():
    """A genuine requests ConnectionError: nothing listens on port 1.

    Made once, outside any caplog block, so urllib3's own debug lines are
    not what a test reads.
    """
    if not _CONNECTION_ERROR:
        try:
            requests.post(RPC_URL, data=b"{}", timeout=2)
        except requests.ConnectionError as e:
            _CONNECTION_ERROR.append(e)
        else:
            raise AssertionError("the request did not fail")
    return _CONNECTION_ERROR[0]


def _bad_response():
    """web3's BadResponseFormat, which quotes the node's whole raw response."""
    try:
        validate_rpc_response_and_raise_if_error(
            {"id": 1, "result": f"{MARKER} {PLANTED}"}, None)
    except Exception as e:
        return e
    raise AssertionError("the response was accepted")


ERRORS = {
    "http_error": (_http_error, "HTTPError: HTTP 429"),
    "connection_error": (_connection_error, "ConnectionError"),
    "bad_response": (_bad_response, "BadResponseFormat"),
}


_connection_error()  # at import, before any test captures logs


def test_the_raw_errors_carry_the_key():
    """The premise: without exc_text() these texts leak the key."""
    for make, _ in ERRORS.values():
        assert PLANTED in str(make())
    assert MARKER in str(_http_error())


# --------------------------------------------------------------------------- #
# exc_text(): requests and web3 errors
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kind", sorted(ERRORS))
def test_exc_text_of_a_requests_error_is_type_and_status(kind):
    make, expected = ERRORS[kind]
    text = exc_text(make())
    assert text == expected
    assert PLANTED not in text and MARKER not in text


def test_exc_text_of_other_requests_errors_is_their_type():
    assert exc_text(requests.exceptions.ReadTimeout(f"read timed out {RPC_URL}")) == "ReadTimeout"
    assert exc_text(requests.HTTPError(f"500 {MARKER} for url: {RPC_URL}")) == "HTTPError"
    assert exc_text(requests.exceptions.InvalidJSONError(f"{MARKER} body")) == "InvalidJSONError"


def test_exc_text_of_a_web3_rpc_error_keeps_only_its_code():
    rpc = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": f"{MARKER} {PLANTED}"}}
    e = Web3RPCError(str(rpc["error"]), rpc_response=rpc)
    assert exc_text(e) == "Web3RPCError: RPC error -32005"
    assert exc_text(Web3RPCError(f"{MARKER} {PLANTED}")) == "Web3RPCError"


def test_exc_text_of_a_revert_is_its_type():
    assert exc_text(ContractLogicError(f"execution reverted: {MARKER}", data="0x")) == "ContractLogicError"


def test_exc_text_of_any_web3_error_is_its_type():
    """Fail-closed for the whole family, not a list of classes that quote the node."""
    e = _bad_response()
    assert MARKER in str(e)  # the premise
    assert exc_text(e) == "BadResponseFormat"
    assert exc_text(TimeExhausted(f"{MARKER} not in chain")) == "TimeExhausted"


def test_exc_text_without_requests_or_web3_rpc_error(monkeypatch):
    """web3 6 has no Web3RPCError; a missing class must match nothing, not raise."""
    from app.services import http_client
    monkeypatch.setattr(http_client, "_Web3RPCError", None)
    rpc = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": MARKER}}
    assert exc_text(Web3RPCError(MARKER, rpc_response=rpc)) == "Web3RPCError"
    monkeypatch.setattr(http_client, "_Web3Error", None)
    monkeypatch.setattr(http_client, "_RequestsError", None)
    monkeypatch.setattr(http_client, "_RequestsHTTPError", None)
    assert exc_text(ValueError("no reference")) == "ValueError: no reference"


def test_exc_text_of_web3s_json_decode_error_drops_the_body():
    """web3 re-raises a JSONDecodeError with the RPC's whole body in it."""
    try:
        FriendlyJsonSerde().json_decode(f"<html>{MARKER} {PLANTED}</html>")
    except json.JSONDecodeError as e:
        assert MARKER in str(e)  # the premise
        text = exc_text(e)
    assert text == "JSONDecodeError at line 1 column 1"
    try:
        json.loads("not json")
    except json.JSONDecodeError as e:
        assert exc_text(e) == "JSONDecodeError at line 1 column 1"


# --------------------------------------------------------------------------- #
# GnosisChainError messages built from an RPC error
# --------------------------------------------------------------------------- #
def _client(chain):
    client = GnosisChainClient(rpc_url=RPC_URL, private_key=KEY, chain_id=100)
    return client, patch.object(GnosisChainClient, "_connect", return_value=(chain.w3, chain.acct))


def _failing_create_batch(chain, make):
    fn = MagicMock()
    fn.build_transaction.side_effect = lambda params: (_ for _ in ()).throw(make())
    chain.contract.functions.createBatch.side_effect = lambda *a: fn


@pytest.mark.parametrize("kind", sorted(ERRORS))
def test_prepare_failure_message_has_no_rpc_text(kind):
    make, expected = ERRORS[kind]
    chain = _Chain(allowance=10**30)
    _failing_create_batch(chain, make)
    client, connected = _client(chain)
    with connected, pytest.raises(GnosisChainError) as info:
        asyncio.run(client.create_batch("0x" + "1" * 40, 24000, 17))
    assert str(info.value) == f"could not prepare transaction: {expected}"
    assert chain.sent == []


@pytest.mark.parametrize("kind", sorted(ERRORS))
def test_unreadable_signer_state_message_has_no_rpc_text(kind):
    make, expected = ERRORS[kind]
    chain = _Chain()
    chain.w3.eth.get_transaction_count.side_effect = lambda *a: (_ for _ in ()).throw(make())
    client, connected = _client(chain)
    with connected, pytest.raises(SignerStateUnavailable) as info:
        asyncio.run(client.check_signer_available())
    assert str(info.value) == f"could not read signer state: {expected}"


# --------------------------------------------------------------------------- #
# The for-owner log sites and responses
# --------------------------------------------------------------------------- #
@pytest.fixture
def chain(monkeypatch):
    """A real chain client (real preflight) on a fake chain, RPC URL with a key."""
    monkeypatch.setattr(settings, "GNOSIS_RPC_URL", RPC_URL)
    c = _Chain(allowance=10**30)
    c.contract.functions.balanceOf.return_value.call.return_value = 10**30
    c.w3.eth.get_balance.return_value = 10**20
    client = GnosisChainClient(rpc_url=RPC_URL, private_key=KEY, chain_id=100)
    with patch.object(ep, "gnosis_chain_client", client), \
         patch.object(GnosisChainClient, "_connect", return_value=(c.w3, c.acct)), \
         patch.object(gnosis_chain, "SIGNER_LOCK_TIMEOUT_SECONDS", 0.05):
        yield c


def _assert_clean(caplog, r, expected):
    # caplog.text holds every record as formatted, tracebacks included.
    for leak in (PLANTED, MARKER, "127.0.0.1", "rpcpath", "apikey"):
        assert leak not in caplog.text, caplog.text
        assert leak not in r.text, r.text
    assert expected in caplog.text  # the type and status are still logged


def _raises(make):
    return lambda *a, **kw: (_ for _ in ()).throw(make())


@pytest.mark.parametrize("kind", sorted(ERRORS))
def test_preflight_failure_is_logged_without_rpc_text(kind, fac, tracker, chain, caplog):  # noqa: F811
    make, expected = ERRORS[kind]
    chain.contract.functions.balanceOf.return_value.call.side_effect = _raises(make)
    with caplog.at_level(logging.INFO):
        r = _post(TestClient(_app(fac), raise_server_exceptions=False))
    assert r.status_code == 503, r.text
    assert f"for-owner: signer preflight failed: {expected}" in caplog.text
    _assert_clean(caplog, r, expected)
    assert fac.settle.await_count == 0


@pytest.mark.parametrize("kind", sorted(ERRORS))
def test_signer_check_failure_is_logged_without_rpc_text(kind, fac, tracker, chain, caplog):  # noqa: F811
    make, expected = ERRORS[kind]
    chain.w3.eth.get_transaction_count.side_effect = _raises(make)
    with caplog.at_level(logging.INFO):
        r = _post(TestClient(_app(fac), raise_server_exceptions=False))
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "SIGNER_STATE_UNAVAILABLE"
    assert ("for-owner: could not check the signer before payment: "
            f"SignerStateUnavailable: could not read signer state: {expected}") in caplog.text
    _assert_clean(caplog, r, expected)
    assert fac.settle.await_count == 0


@pytest.mark.parametrize("kind", sorted(ERRORS))
def test_create_batch_failure_is_logged_without_rpc_text(kind, fac, tracker, chain, caplog):  # noqa: F811
    make, expected = ERRORS[kind]
    _failing_create_batch(chain, make)
    with caplog.at_level(logging.INFO):
        r = _post(TestClient(_app(fac), raise_server_exceptions=False))
    assert r.status_code == 500, r.text
    assert r.json()["detail"]["code"] == "DELIVERY_FAILED_AFTER_PAYMENT"
    assert ("for-owner: createBatch failed: "
            f"GnosisChainError: could not prepare transaction: {expected}") in caplog.text
    _assert_clean(caplog, r, expected)
    assert chain.sent == []
