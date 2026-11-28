"""A notary-signed upload is held to the upload size limit after signing.

Signing adds a signature entry and re-serialises the document, so the stored
bytes can be larger than the file that passed the size check. The signed
bytes are checked again before payment settlement and the upload.
"""
import io
import json
from unittest.mock import AsyncMock, patch

from eth_account import Account
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.services.provenance import ProvenanceService
from app.services.signing import SigningService

VALID_STAMP_ID = "a" * 64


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
