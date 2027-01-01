"""A notary-signed upload is held to the upload size limit after signing.

Signing adds a signature entry and re-serialises the document, so the stored
bytes can be larger than the file that passed the size check. The signed
bytes are checked again before payment settlement and the upload.
"""
import io
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from eth_account import Account
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services.metrics import notary_signatures_total, uploads_total
from app.services.provenance import ProvenanceService, SignedDocumentTooLargeError
from app.services.signing import SigningService
from app.x402.dependency import require_x402_payment
from app.x402.middleware import X402Middleware
from app.x402.ratelimit import reset_rate_limiter
from tests.test_x402_integration import create_valid_payment_header, verify_as_signer

VALID_STAMP_ID = "a" * 64
# The payer of create_valid_payment_header(), which verify_as_signer() reports.
PAYER = "0x1234567890abcdef1234567890abcdef12345678"


def _nested_document(depth: int, leaves: int) -> bytes:
    inner = [0] * leaves
    for _ in range(depth):
        inner = [inner]
    return json.dumps({"data": inner}, separators=(",", ":")).encode()


def _service():
    return ProvenanceService(SigningService(Account.create().key.hex()))


def test_signed_document_over_the_limit_is_refused_before_upload(monkeypatch):
    monkeypatch.setattr(settings, "NOTARY_ENABLED", True)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)
    monkeypatch.setattr(settings, "X402_ENABLED", False)
    body = _nested_document(depth=60, leaves=20000)
    assert len(body) < 1024 * 1024

    upload = AsyncMock(return_value="b" * 64)
    with patch("app.api.endpoints.data.get_provenance_service", return_value=_service()), \
         patch("app.api.endpoints.data.upload_data_to_swarm", upload):
        r = TestClient(app).post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&sign=notary",
            files={"file": ("doc.json", io.BytesIO(body), "application/json")},
        )

    sent = upload.await_args.kwargs["data"] if upload.await_args else b""
    assert r.status_code == 413, f"status {r.status_code}, {len(sent)} bytes sent to the upload"
    assert r.json()["detail"]["code"] == "FILE_TOO_LARGE"
    upload.assert_not_awaited()


def test_small_signed_document_still_uploads(monkeypatch):
    monkeypatch.setattr(settings, "NOTARY_ENABLED", True)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)
    monkeypatch.setattr(settings, "X402_ENABLED", False)
    upload = AsyncMock(return_value="b" * 64)
    with patch("app.api.endpoints.data.get_provenance_service", return_value=_service()), \
         patch("app.api.endpoints.data.upload_data_to_swarm", upload):
        r = TestClient(app).post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&sign=notary",
            files={"file": ("doc.json", io.BytesIO(b'{"data": {"a": 1}}'), "application/json")},
        )
    assert r.status_code == 200, r.text
    upload.assert_awaited_once()


def _padded_document(pad: int) -> bytes:
    return json.dumps({"data": {"pad": "x" * pad}}, separators=(",", ":")).encode()


def _fixed_time_service():
    """A notary service that always signs with the same timestamp, so a
    document's signed size is the same when the test measures it and when the
    route signs it."""
    service = _service()
    sign = service.sign_document
    at = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)
    service.sign_document = lambda raw, timestamp=None, **kw: sign(raw, at, **kw)
    return service


@pytest.mark.parametrize("over_by,status", [(-1, 200), (0, 200), (1, 413)])
def test_signed_document_at_the_limit_boundary(monkeypatch, over_by, status):
    monkeypatch.setattr(settings, "NOTARY_ENABLED", True)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)
    monkeypatch.setattr(settings, "X402_ENABLED", False)
    max_size = 1024 * 1024
    service = _fixed_time_service()

    def signed_size(pad):
        return len(service.sign_document(_padded_document(pad)).raw_json.encode("utf-8"))

    # Each padding character adds one byte to the signed document; measure the
    # rest rather than assume it.
    overhead = signed_size(0)
    pad = max_size + over_by - overhead
    assert signed_size(pad) == max_size + over_by
    body = _padded_document(pad)
    assert len(body) < max_size

    upload = AsyncMock(return_value="b" * 64)
    with patch("app.api.endpoints.data.get_provenance_service", return_value=service), \
         patch("app.api.endpoints.data.upload_data_to_swarm", upload):
        r = TestClient(app).post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&sign=notary",
            files={"file": ("doc.json", io.BytesIO(body), "application/json")},
        )

    assert r.status_code == status, r.text
    if status == 200:
        upload.assert_awaited_once()
        assert len(upload.await_args.kwargs["data"]) == max_size + over_by
    else:
        assert r.json()["detail"]["code"] == "FILE_TOO_LARGE"
        upload.assert_not_awaited()


def test_same_input_without_signing_uploads_unchanged(monkeypatch):
    # The document refused once signed is under the limit as sent, so without
    # sign=notary it uploads as is: the second check belongs to signing only.
    monkeypatch.setattr(settings, "NOTARY_ENABLED", True)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)
    monkeypatch.setattr(settings, "X402_ENABLED", False)
    body = _nested_document(depth=60, leaves=20000)
    signed = _service().sign_document(body).raw_json.encode("utf-8")
    assert len(body) < 1024 * 1024 < len(signed)

    upload = AsyncMock(return_value="b" * 64)
    with patch("app.api.endpoints.data.upload_data_to_swarm", upload):
        r = TestClient(app).post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}",
            files={"file": ("doc.json", io.BytesIO(body), "application/json")},
        )

    assert r.status_code == 200, r.text
    upload.assert_awaited_once()
    assert upload.await_args.kwargs["data"] == body


@pytest.fixture
def x402_on(monkeypatch):
    monkeypatch.setattr(settings, "X402_ENABLED", True)
    monkeypatch.setattr(settings, "X402_PAY_TO_ADDRESS", "0xpayee")
    monkeypatch.setattr(settings, "X402_NETWORK", "base-sepolia")
    reset_rate_limiter()
    with patch("app.x402.dependency._calculate_price_for_request",
               new=AsyncMock(return_value={"price_usd": 0.02, "description": "t"})):
        yield
    reset_rate_limiter()


def test_paid_signed_document_over_the_limit_is_not_charged(x402_on, monkeypatch):
    # app.main attaches the payment dependency only when X402_ENABLED was on at
    # its first import, so mount the real router with it, as app.main does.
    from app.api.endpoints import data
    from app.services.stamp_ownership import stamp_ownership_manager
    monkeypatch.setattr(settings, "NOTARY_ENABLED", True)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)
    monkeypatch.setitem(stamp_ownership_manager._registry, VALID_STAMP_ID,
                        {"owner": PAYER, "mode": "paid"})
    body = _nested_document(depth=60, leaves=20000)
    assert len(body) < 1024 * 1024

    fac = MagicMock()
    fac.verify = verify_as_signer()
    fac.settle = AsyncMock()
    paid_app = FastAPI()
    paid_app.include_router(data.router, prefix="/api/v1/data",
                            dependencies=[Depends(require_x402_payment)])
    paid_app.add_middleware(X402Middleware, facilitator_client=fac)

    settle = AsyncMock()
    upload = AsyncMock(return_value="b" * 64)
    with patch("app.x402.dependency._get_facilitator_client", return_value=fac), \
         patch("app.api.endpoints.data.get_provenance_service", return_value=_service()), \
         patch("app.api.endpoints.data.validate_stamp_for_upload", new=AsyncMock(return_value={})), \
         patch("app.api.endpoints.data.settle_payment", new=settle), \
         patch("app.api.endpoints.data.upload_data_to_swarm", upload):
        r = TestClient(paid_app).post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&sign=notary",
            files={"file": ("doc.json", io.BytesIO(body), "application/json")},
            headers={"X-PAYMENT": create_valid_payment_header()},
        )

    assert r.status_code == 413, r.text
    assert r.json()["detail"]["code"] == "FILE_TOO_LARGE"
    fac.verify.assert_awaited_once()  # the payment was checked, so it reached the route
    assert settle.await_count == 0
    fac.settle.assert_not_awaited()
    assert "X-Payment-Status" not in r.headers
    upload.assert_not_awaited()


# --- #778: the signed document is bounded while it is serialised -------------

LIMIT = 1024 * 1024  # MAX_UPLOAD_SIZE_MB=1


def _count_indented_output(monkeypatch):
    """Count the characters the indented JSON encoder produces.

    Signing writes the stored document with indent=2, and every indented
    json.dumps goes through JSONEncoder.iterencode; the compact canonical form
    and the JSON responses do not use indent, so they are not counted.
    """
    produced = {"chars": 0}
    original = json.JSONEncoder.iterencode

    def counting(self, o, _one_shot=False):
        chunks = original(self, o, _one_shot)
        if self.indent is None:
            return chunks

        def tally():
            for chunk in chunks:
                produced["chars"] += len(chunk)
                yield chunk
        return tally()

    monkeypatch.setattr(json.JSONEncoder, "iterencode", counting)
    return produced


def _counter(metric, status):
    return metric.labels(status=status)._value.get()


def _sign_upload(monkeypatch, body):
    monkeypatch.setattr(settings, "NOTARY_ENABLED", True)
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)
    monkeypatch.setattr(settings, "X402_ENABLED", False)
    upload = AsyncMock(return_value="b" * 64)
    with patch("app.api.endpoints.data.get_provenance_service", return_value=_service()), \
         patch("app.api.endpoints.data.upload_data_to_swarm", upload):
        r = TestClient(app).post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&sign=notary",
            files={"file": ("doc.json", io.BytesIO(body), "application/json")},
        )
    return r, upload


def test_deep_body_near_the_limit_is_refused_before_it_is_fully_serialised(monkeypatch):
    # About 1 MB in, about 60 MB once indented: the refusal must come while
    # writing, not after the whole document has been built.
    body = _nested_document(depth=60, leaves=500_000)
    assert LIMIT - 64 * 1024 < len(body) < LIMIT
    produced = _count_indented_output(monkeypatch)

    r, upload = _sign_upload(monkeypatch, body)

    assert r.status_code == 413, r.text
    detail = r.json()["detail"]
    assert detail == {
        "code": "FILE_TOO_LARGE",
        "message": "Signed document exceeds maximum size of 1 MB.",
        "max_size_mb": 1,
    }
    upload.assert_not_awaited()
    # Writing stopped just past the limit: at most one more chunk, which here
    # is one indented line.
    assert LIMIT < produced["chars"] <= LIMIT + 1024, produced["chars"]


def test_refused_signed_document_counts_once_as_notary_and_upload_error(monkeypatch):
    notary_before = _counter(notary_signatures_total, "error")
    uploads_before = _counter(uploads_total, "error")
    success_before = _counter(notary_signatures_total, "success")

    r, _ = _sign_upload(monkeypatch, _nested_document(depth=60, leaves=20000))

    assert r.status_code == 413
    assert _counter(notary_signatures_total, "error") == notary_before + 1
    assert _counter(uploads_total, "error") == uploads_before + 1
    assert _counter(notary_signatures_total, "success") == success_before


def test_stored_bytes_are_the_indented_document_as_before(monkeypatch):
    # Byte for byte what json.dumps(indent=2) of the signed document gives,
    # including the \u escapes of non-ASCII text.
    body = json.dumps({
        "data": {"name": "žaba \U0001f438", "n": [1, 2.5, None, True], "nested": {"k": "v"}},
        "signatures": [{"type": "other"}],
        "extra": "kept",
    }).encode()
    r, upload = _sign_upload(monkeypatch, body)
    assert r.status_code == 200, r.text
    sent = upload.await_args.kwargs["data"]
    assert sent == json.dumps(json.loads(sent), indent=2).encode("utf-8")
    assert sent.startswith(b'{\n  "data": {\n    "name": "\\u017eaba \\ud83d\\udc38",')


class TestBoundedSigning:
    """ProvenanceService.sign_document(max_bytes=...) directly."""

    TIMESTAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    RAW = json.dumps({"data": {"b": [1, {"c": "é"}], "a": 2}, "signatures": []}).encode()

    @pytest.fixture
    def service(self, monkeypatch):
        monkeypatch.setattr(settings, "NOTARY_ENABLED", True)
        return _service()

    def test_unbounded_output_is_the_indented_document(self, service):
        signed = service.sign_document(self.RAW, self.TIMESTAMP)
        expected = dict(json.loads(self.RAW))
        expected["signatures"] = signed.signatures
        assert signed.raw_json == json.dumps(expected, indent=2)

    def test_output_exactly_at_the_limit_is_kept(self, service):
        full = service.sign_document(self.RAW, self.TIMESTAMP).raw_json
        signed = service.sign_document(self.RAW, self.TIMESTAMP, max_bytes=len(full))
        assert signed.raw_json == full

    def test_output_one_byte_over_the_limit_is_refused(self, service):
        full = service.sign_document(self.RAW, self.TIMESTAMP).raw_json
        with pytest.raises(SignedDocumentTooLargeError):
            service.sign_document(self.RAW, self.TIMESTAMP, max_bytes=len(full) - 1)

    def test_refusal_stops_the_writer_early(self, service, monkeypatch):
        raw = _nested_document(depth=60, leaves=20000)  # about 2.5 MB indented
        produced = _count_indented_output(monkeypatch)
        with pytest.raises(SignedDocumentTooLargeError):
            service.sign_document(raw, self.TIMESTAMP, max_bytes=64 * 1024)
        assert 64 * 1024 < produced["chars"] <= 64 * 1024 + 1024, produced["chars"]
