# tests/test_upload_sync_failure.py
"""Bee 2.8.4+ "could not sync chunk" and upload timeouts get their own answer (#816).

Bee 2.8.4 and later answer a direct upload (deferred=false) with
500 {"message": "could not sync chunk"} when no node at the chunk's full
storage radius gave a receipt (Bee v2.8.5 pkg/api/api.go:143). The gateway
used to answer that, and its own read timeout, with "502 ... The Bee node may
be unavailable". Now:

- the Bee refusal is 502 UPLOAD_SYNC_FAILED, answered before the stamp
  diagnosis, so a nearly full or not yet usable stamp cannot hide it;
- a read timeout is 502 UPLOAD_TIMEOUT, but only when the stamp diagnosis
  finds nothing: a stamp reason (a full batch can time out) still wins;
- anything else keeps the old 502 text.
"""
import io
import tarfile
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.main import app
from app.services.swarm_api import (
    is_bee_could_not_sync,
    is_upload_read_timeout,
    upload_sync_failed_detail,
    upload_timeout_detail,
)

STAMP = "a" * 64
CHUNK_STAMP = "a" * 226
BEE_URL = "http://localhost:1633/bzz"

client = TestClient(app)

STAMP_REASON = {
    "code": "NEARLY_FULL",
    "message": "Upload may have failed because the stamp is nearly full.",
    "suggestion": "Buy a new stamp.",
    "stamp_status": None,
}


def _bee_error(status=500, *, json=None, content=None):
    request = httpx2.Request("POST", BEE_URL)
    if json is not None:
        response = httpx2.Response(status, json=json, request=request)
    else:
        response = httpx2.Response(status, content=content or b"", request=request)
    return httpx2.HTTPStatusError(f"HTTP {status}", request=request, response=response)


def _could_not_sync():
    return _bee_error(json={"code": 500, "message": "could not sync chunk"})


def _read_timeout():
    return httpx2.ReadTimeout("", request=httpx2.Request("POST", BEE_URL))


def _tar():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name="file.txt")
        info.size = 7
        tar.addfile(info, io.BytesIO(b"content"))
    return buf.getvalue()


def _post_data(deferred=None):
    q = f"/api/v1/data/?stamp_id={STAMP}"
    if deferred is not None:
        q += f"&deferred={str(deferred).lower()}"
    return client.post(q, files={"file": ("a.json", io.BytesIO(b'{"a":1}'), "application/json")})


def _post_manifest(deferred=None):
    q = f"/api/v1/data/manifest?stamp_id={STAMP}"
    if deferred is not None:
        q += f"&deferred={str(deferred).lower()}"
    return client.post(q, files={"file": ("f.tar", io.BytesIO(_tar()), "application/x-tar")})


ROUTES = [
    pytest.param("app.api.endpoints.data.upload_data_to_swarm", _post_data, 60,
                 "Failed to upload data to Swarm", id="data"),
    pytest.param("app.api.endpoints.data.upload_collection_to_swarm", _post_manifest, 120,
                 "Failed to upload collection to Swarm", id="manifest"),
]


# --------------------------------------------------------------------------- #
# Classifier
# --------------------------------------------------------------------------- #
class TestClassifier:
    @pytest.mark.parametrize("message", [
        "could not sync chunk",
        "pusher: could not sync chunk",
        "  Could Not Sync Chunk ",
    ])
    def test_bee_could_not_sync_matches(self, message):
        assert is_bee_could_not_sync(_bee_error(json={"code": 500, "message": message}))

    @pytest.mark.parametrize("exc", [
        pytest.param(_bee_error(json={"code": 500, "message": "done split failed"}), id="other-500"),
        pytest.param(_bee_error(content=b"<html>could not sync chunk</html>"), id="html-500"),
        pytest.param(_bee_error(content=b""), id="empty-500"),
        pytest.param(_bee_error(json=["could not sync chunk"]), id="json-not-object"),
        pytest.param(_bee_error(json={"code": 500, "message": 7}), id="message-not-text"),
        pytest.param(_bee_error(400, json={"code": 400, "message": "could not sync chunk"}), id="400"),
        pytest.param(_bee_error(502, json={"code": 502, "message": "could not sync chunk"}), id="502"),
        pytest.param(_read_timeout(), id="timeout"),
        pytest.param(httpx2.HTTPError("could not sync chunk"), id="plain-http-error"),
    ])
    def test_anything_else_does_not_match(self, exc):
        assert not is_bee_could_not_sync(exc)

    def test_only_a_read_timeout_is_an_upload_timeout(self):
        from app.services.bee_gate import BeeBusyError
        req = httpx2.Request("POST", BEE_URL)
        assert is_upload_read_timeout(httpx2.ReadTimeout("", request=req))
        for exc in (httpx2.ConnectTimeout("", request=req), httpx2.PoolTimeout("", request=req),
                    httpx2.WriteTimeout("", request=req), httpx2.ConnectError("", request=req),
                    BeeBusyError("busy"), _could_not_sync()):
            assert not is_upload_read_timeout(exc), type(exc).__name__

    def test_messages_offer_deferred_only_for_a_direct_upload(self):
        for detail_of in (upload_sync_failed_detail, lambda d: upload_timeout_detail(60, d)):
            assert "deferred=true" in detail_of(False)["message"]
            assert "deferred=true" not in detail_of(True)["message"]

    def test_messages_promise_nothing_about_charges(self):
        for detail in (upload_sync_failed_detail(False), upload_timeout_detail(60, False)):
            text = detail["message"].lower()
            assert "charged" not in text and "refund" not in text

    @pytest.mark.asyncio
    async def test_bee_body_survives_raise_for_status_in_the_upload_call(self):
        """The real upload function re-raises an error the classifier can read."""
        from app.services.swarm_api import upload_data_to_swarm
        request = httpx2.Request("POST", BEE_URL)
        response = httpx2.Response(500, json={"code": 500, "message": "could not sync chunk"},
                                   request=request)
        mock_client = MagicMock()
        mock_client.post = AsyncMock(return_value=response)
        with patch("app.services.swarm_api.get_client", return_value=mock_client):
            with pytest.raises(httpx2.HTTPStatusError) as exc:
                await upload_data_to_swarm(b"{}", STAMP)
        assert is_bee_could_not_sync(exc.value)
        assert mock_client.post.call_args.kwargs["timeout"] == 60


# --------------------------------------------------------------------------- #
# POST /api/v1/data/ and /api/v1/data/manifest, free path
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("target,post,timeout_s,old_text", ROUTES)
class TestUploadRoutes:
    def test_could_not_sync_is_upload_sync_failed_before_stamp_diagnosis(
            self, target, post, timeout_s, old_text):
        check = AsyncMock(return_value=STAMP_REASON)
        with patch(target, new=AsyncMock(side_effect=_could_not_sync())), \
             patch("app.api.endpoints.data.check_upload_failure_reason", new=check):
            r = post()
        assert r.status_code == 502
        body = r.json()
        assert body["code"] == "UPLOAD_SYNC_FAILED"
        assert body["detail"]["code"] == "UPLOAD_SYNC_FAILED"
        assert body["detail"]["stamp_id"] == STAMP
        assert "could not sync chunk" in body["message"]
        assert "deferred=true" in body["message"]
        assert "may be unavailable" not in body["message"]
        check.assert_not_called()

    def test_could_not_sync_on_a_deferred_upload_has_no_deferred_hint(
            self, target, post, timeout_s, old_text):
        with patch(target, new=AsyncMock(side_effect=_could_not_sync())), \
             patch("app.api.endpoints.data.check_upload_failure_reason", new=AsyncMock(return_value=None)):
            r = post(deferred=True)
        assert r.json()["code"] == "UPLOAD_SYNC_FAILED"
        assert "deferred=true" not in r.json()["message"]

    def test_timeout_without_a_stamp_reason_is_upload_timeout(
            self, target, post, timeout_s, old_text):
        check = AsyncMock(return_value=None)
        with patch(target, new=AsyncMock(side_effect=_read_timeout())), \
             patch("app.api.endpoints.data.check_upload_failure_reason", new=check):
            r = post()
        assert r.status_code == 502
        body = r.json()
        assert body["code"] == "UPLOAD_TIMEOUT"
        assert f"within {timeout_s} seconds" in body["message"]
        assert body["detail"]["stamp_id"] == STAMP
        check.assert_awaited_once()

    def test_timeout_with_a_stamp_reason_keeps_the_stamp_400(
            self, target, post, timeout_s, old_text):
        """A full batch can time out; the stamp diagnosis still answers (#819)."""
        check = AsyncMock(return_value=STAMP_REASON)
        with patch(target, new=AsyncMock(side_effect=_read_timeout())), \
             patch("app.api.endpoints.data.check_upload_failure_reason", new=check):
            r = post()
        assert r.status_code == 400
        assert r.json()["code"] == "NEARLY_FULL"

    @pytest.mark.parametrize("exc", [
        pytest.param(_bee_error(json={"code": 500, "message": "done split failed"}), id="other-500"),
        pytest.param(httpx2.ConnectTimeout("", request=httpx2.Request("POST", BEE_URL)), id="connect-timeout"),
    ])
    def test_other_failures_keep_the_old_502(self, target, post, timeout_s, old_text, exc):
        check = AsyncMock(return_value=None)
        with patch(target, new=AsyncMock(side_effect=exc)), \
             patch("app.api.endpoints.data.check_upload_failure_reason", new=check):
            r = post()
        assert r.status_code == 502
        assert old_text in r.json()["detail"]
        check.assert_awaited_once()


# --------------------------------------------------------------------------- #
# Paid uploads: settled before Bee, so the answer must not say "not charged"
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("target,path,files", [
    pytest.param("app.api.endpoints.data.upload_data_to_swarm", "/api/v1/data/",
                 lambda: {"file": ("a.json", b'{"a":1}', "application/json")}, id="data"),
    pytest.param("app.api.endpoints.data.upload_collection_to_swarm", "/api/v1/data/manifest",
                 lambda: {"file": ("f.tar", _tar(), "application/x-tar")}, id="manifest"),
])
def test_paid_upload_sync_failure_reports_the_settled_payment(target, path, files, monkeypatch):
    from app.api.endpoints import data
    from app.core.config import settings
    from app.services.stamp_ownership import stamp_ownership_manager
    from app.x402.dependency import require_x402_payment
    from app.x402.middleware import X402Middleware
    from app.x402.models_v1 import SettleResponse
    from app.x402.ratelimit import reset_rate_limiter
    from tests.test_x402_integration import create_valid_payment_header, verify_as_signer

    tx = "0x" + "cd" * 32
    monkeypatch.setattr(settings, "X402_ENABLED", True)
    monkeypatch.setattr(settings, "X402_PAY_TO_ADDRESS", "0xpayee")
    monkeypatch.setattr(settings, "X402_NETWORK", "base-sepolia")
    # Owned by the payment's signer, the payer the facilitator reports (#647).
    monkeypatch.setitem(stamp_ownership_manager._registry, STAMP,
                        {"owner": "0x1234567890abcdef1234567890abcdef12345678", "mode": "paid"})
    fac = MagicMock()
    fac.verify = verify_as_signer()
    fac.settle = AsyncMock(return_value=SettleResponse(success=True, transaction=tx,
                                                       network="base-sepolia"))
    check = AsyncMock(return_value=STAMP_REASON)
    reset_rate_limiter()
    paid_app = FastAPI()
    paid_app.include_router(data.router, prefix="/api/v1/data",
                            dependencies=[Depends(require_x402_payment)])
    paid_app.add_middleware(X402Middleware, facilitator_client=fac)
    try:
        with patch("app.x402.dependency._calculate_price_for_request",
                   new=AsyncMock(return_value={"price_usd": 0.02, "description": "t"})), \
             patch("app.x402.dependency._get_facilitator_client", return_value=fac), \
             patch("app.api.endpoints.data.validate_stamp_for_upload", new=AsyncMock(return_value={})), \
             patch("app.api.endpoints.data.check_upload_failure_reason", new=check), \
             patch(target, new=AsyncMock(side_effect=_could_not_sync())):
            r = TestClient(paid_app).post(f"{path}?stamp_id={STAMP}", files=files(),
                                          headers={"X-PAYMENT": create_valid_payment_header()})
    finally:
        reset_rate_limiter()
    fac.settle.assert_awaited_once()
    assert r.status_code == 502
    # This test app has no top-level error envelope (app.main adds it), so
    # the code and message are read from `detail`.
    detail = r.json()["detail"]
    assert detail["code"] == "UPLOAD_SYNC_FAILED"
    assert r.headers["X-Payment-Transaction"] == tx
    assert r.headers["X-Payment-Status"] == "settled_not_delivered"
    text = detail["message"].lower()
    assert "charged" not in text and "refund" not in text
    check.assert_not_called()


# --------------------------------------------------------------------------- #
# POST /api/v1/chunks/
# --------------------------------------------------------------------------- #
def _chunk_settings():
    ms = MagicMock()
    ms.CHUNK_UPLOAD_ENABLED = True
    ms.CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST = 4104
    ms.X402_ENABLED = True
    ms.BANDWIDTH_CREDIT_MIN_TOPUP_MB = 100
    ms.BANDWIDTH_CREDIT_MAX_TOPUP_MB = 1_000_000
    ms.X402_BANDWIDTH_USD_PER_GB = 0.10
    return ms


class TestChunks:
    def _post(self, exc, deferred=None):
        mgr = MagicMock()
        mgr.resolve_token.return_value = "0xowner"
        mgr.debit.return_value = (True, 4096)
        url = "/api/v1/chunks/" + (f"?deferred={str(deferred).lower()}" if deferred is not None else "")
        with patch("app.api.endpoints.chunks.settings", _chunk_settings()), \
             patch("app.api.endpoints.chunks.bandwidth_credit_manager", mgr), \
             patch("app.api.endpoints.chunks.upload_chunk_to_swarm", new=AsyncMock(side_effect=exc)):
            r = client.post(url, content=b"x" * 8,
                            headers={"Swarm-Postage-Stamp": CHUNK_STAMP,
                                     "X-Bandwidth-Credit-Token": "tok"})
        return r, mgr

    def test_could_not_sync_is_upload_sync_failed_and_refunds(self):
        r, mgr = self._post(_could_not_sync())
        assert r.status_code == 502
        assert r.json()["code"] == "UPLOAD_SYNC_FAILED"
        assert "deferred=true" in r.json()["message"]
        mgr.credit.assert_called_once_with("0xowner", 8)

    def test_could_not_sync_on_a_deferred_chunk_has_no_deferred_hint(self):
        r, _ = self._post(_could_not_sync(), deferred=True)
        assert r.json()["code"] == "UPLOAD_SYNC_FAILED"
        assert "deferred=true" not in r.json()["message"]

    def test_timeout_is_upload_timeout_and_refunds(self):
        r, mgr = self._post(_read_timeout())
        assert r.status_code == 502
        assert r.json()["code"] == "UPLOAD_TIMEOUT"
        assert "within 60 seconds" in r.json()["message"]
        mgr.credit.assert_called_once_with("0xowner", 8)

    def test_other_bee_errors_keep_the_old_502(self):
        r, mgr = self._post(_bee_error(json={"code": 500, "message": "done split failed"}))
        assert r.status_code == 502
        assert r.json()["detail"] == (
            "Could not forward the chunk. The Bee node may be unavailable or the stamp invalid.")
        mgr.credit.assert_called_once_with("0xowner", 8)
