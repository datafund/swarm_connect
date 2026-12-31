# tests/test_stamp_validation.py
"""
Tests for improved stamp validation with better error messages.
Issue #23: https://github.com/datafund/swarm_connect/issues/23
"""
import pytest
from unittest.mock import patch, MagicMock
from fastapi.testclient import TestClient

from app.main import app
from app.services.swarm_api import (
    validate_stamp_for_upload,
    check_upload_failure_reason,
    get_stamp_health_check,
    StampValidationError,
    UTILIZATION_THRESHOLD_WARNING,
    UTILIZATION_THRESHOLD_CRITICAL,
    UTILIZATION_THRESHOLD_FULL,
    TTL_THRESHOLD_LOW
)

client = TestClient(app)

VALID_STAMP_ID = "a" * 64
NONEXISTENT_STAMP_ID = "d" * 64


# =============================================================================
# Test Data Fixtures
# =============================================================================

def make_stamp(
    batch_id=None,
    local=True,
    usable=True,
    utilization_percent=50.0,
    utilization_status="ok",
    batch_ttl=86400,
    expected_expiration="2026-01-12-17-30"
):
    """Helper to create stamp test data."""
    if batch_id is None:
        batch_id = VALID_STAMP_ID
    return {
        "batchID": batch_id,
        "local": local,
        "usable": usable,
        "utilizationPercent": utilization_percent,
        "utilizationStatus": utilization_status,
        "utilizationWarning": None,
        "batchTTL": batch_ttl,
        "expectedExpiration": expected_expiration,
        "depth": 20,
        "bucketDepth": 16,
        "amount": "100000000"
    }


# =============================================================================
# validate_stamp_for_upload() Tests
# =============================================================================

class TestValidateStampForUpload:
    """Tests for the validate_stamp_for_upload function."""

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_stamp_not_found(self, mock_get_stamps):
        """Should raise StampValidationError with NOT_FOUND code when stamp doesn't exist."""
        mock_get_stamps.return_value = []

        with pytest.raises(StampValidationError) as exc_info:
            await validate_stamp_for_upload(NONEXISTENT_STAMP_ID)

        assert exc_info.value.code == "NOT_FOUND"
        assert exc_info.value.status == "not_found"
        assert "not found" in exc_info.value.message.lower()
        assert exc_info.value.suggestion  # Should have a suggestion

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_stamp_not_local(self, mock_get_stamps):
        """Should raise StampValidationError with NOT_LOCAL code when stamp isn't owned by node."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, local=False)]

        with pytest.raises(StampValidationError) as exc_info:
            await validate_stamp_for_upload(VALID_STAMP_ID)

        assert exc_info.value.code == "NOT_LOCAL"
        assert exc_info.value.status == "not_local"
        assert "not owned" in exc_info.value.message.lower()
        assert exc_info.value.suggestion
        assert exc_info.value.stamp_data is not None

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_stamp_expired(self, mock_get_stamps):
        """Should raise StampValidationError with EXPIRED code when TTL is 0."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, batch_ttl=0)]

        with pytest.raises(StampValidationError) as exc_info:
            await validate_stamp_for_upload(VALID_STAMP_ID)

        assert exc_info.value.code == "EXPIRED"
        assert exc_info.value.status == "expired"
        assert "expired" in exc_info.value.message.lower()
        assert exc_info.value.suggestion

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_stamp_negative_ttl(self, mock_get_stamps):
        """Should treat negative TTL as expired."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, batch_ttl=-100)]

        with pytest.raises(StampValidationError) as exc_info:
            await validate_stamp_for_upload(VALID_STAMP_ID)

        assert exc_info.value.code == "EXPIRED"

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_stamp_not_usable(self, mock_get_stamps):
        """Should raise StampValidationError with NOT_USABLE code when stamp isn't usable yet."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, usable=False)]

        with pytest.raises(StampValidationError) as exc_info:
            await validate_stamp_for_upload(VALID_STAMP_ID)

        assert exc_info.value.code == "NOT_USABLE"
        assert exc_info.value.status == "not_usable"
        assert "30-90 seconds" in exc_info.value.message or "propagate" in exc_info.value.message.lower()
        assert exc_info.value.suggestion

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_stamp_full(self, mock_get_stamps):
        """Should raise StampValidationError with FULL code when stamp is at 100% utilization."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=100.0)]

        with pytest.raises(StampValidationError) as exc_info:
            await validate_stamp_for_upload(VALID_STAMP_ID)

        assert exc_info.value.code == "FULL"
        assert exc_info.value.status == "full"
        assert "100%" in exc_info.value.message or "full" in exc_info.value.message.lower()

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_valid_stamp_returns_info(self, mock_get_stamps):
        """Should return stamp info when stamp is valid."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID)]

        result = await validate_stamp_for_upload(VALID_STAMP_ID)

        assert result["batchID"] == VALID_STAMP_ID
        assert result["usable"] is True
        assert result["local"] is True
        assert "warnings" in result
        assert isinstance(result["warnings"], list)

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_valid_stamp_case_insensitive(self, mock_get_stamps):
        """Should match stamp ID case-insensitively."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID.upper())]

        result = await validate_stamp_for_upload(VALID_STAMP_ID)

        assert result["batchID"] == VALID_STAMP_ID.upper()

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_low_ttl_warning(self, mock_get_stamps):
        """Should return LOW_TTL warning when TTL is below threshold."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, batch_ttl=1800)]  # 30 minutes

        result = await validate_stamp_for_upload(VALID_STAMP_ID)

        assert any(w["code"] == "LOW_TTL" for w in result["warnings"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_nearly_full_warning(self, mock_get_stamps):
        """Should return NEARLY_FULL warning when utilization is 95%+."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=97.0)]

        result = await validate_stamp_for_upload(VALID_STAMP_ID)

        assert any(w["code"] == "NEARLY_FULL" for w in result["warnings"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_high_utilization_warning(self, mock_get_stamps):
        """Should return HIGH_UTILIZATION warning when utilization is 80%+."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=85.0)]

        result = await validate_stamp_for_upload(VALID_STAMP_ID)

        assert any(w["code"] == "HIGH_UTILIZATION" for w in result["warnings"])


# =============================================================================
# check_upload_failure_reason() Tests
# =============================================================================

class TestCheckUploadFailureReason:
    """Tests for the check_upload_failure_reason function."""

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_not_found_returns_structured_error(self, mock_get_stamps):
        """Should return structured error when stamp not found."""
        mock_get_stamps.return_value = []

        result = await check_upload_failure_reason(NONEXISTENT_STAMP_ID, "Some error")

        assert result is not None
        assert result["code"] == "NOT_FOUND"
        assert "message" in result
        assert "suggestion" in result

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_not_local_returns_structured_error(self, mock_get_stamps):
        """Should return structured error when stamp is not local."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, local=False)]

        result = await check_upload_failure_reason(VALID_STAMP_ID, "Some error")

        assert result is not None
        assert result["code"] == "NOT_LOCAL"
        assert result["stamp_status"] is not None
        assert result["stamp_status"]["local"] is False

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_expired_returns_structured_error(self, mock_get_stamps):
        """Should return structured error when stamp is expired."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, batch_ttl=0)]

        result = await check_upload_failure_reason(VALID_STAMP_ID, "Some error")

        assert result is not None
        assert result["code"] == "EXPIRED"

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_not_usable_returns_structured_error(self, mock_get_stamps):
        """Should return structured error when stamp is not usable."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, usable=False)]

        result = await check_upload_failure_reason(VALID_STAMP_ID, "Some error")

        assert result is not None
        assert result["code"] == "NOT_USABLE"
        assert "30-90" in result["suggestion"] or "propagat" in result["suggestion"].lower()

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_full_returns_structured_error(self, mock_get_stamps):
        """Should return structured error when stamp is full."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=100.0)]

        result = await check_upload_failure_reason(VALID_STAMP_ID, "Some error")

        assert result is not None
        assert result["code"] == "FULL"

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_nearly_full_returns_structured_error(self, mock_get_stamps):
        """Should return structured error when stamp is nearly full."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=97.0, utilization_status="critical")]

        result = await check_upload_failure_reason(VALID_STAMP_ID, "Original error message")

        assert result is not None
        assert result["code"] == "NEARLY_FULL"
        # Should include original error for context
        assert "original_error" in result or "Original error" in result.get("message", "")

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_valid_stamp_returns_none(self, mock_get_stamps):
        """Should return None when stamp is valid (cause unknown)."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID)]

        result = await check_upload_failure_reason(VALID_STAMP_ID, "Some error")

        assert result is None


# =============================================================================
# get_stamp_health_check() Tests
# =============================================================================

class TestGetStampHealthCheck:
    """Tests for the get_stamp_health_check function."""

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_healthy_stamp(self, mock_get_stamps):
        """Should return can_upload=True with no errors for healthy stamp."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["stamp_id"] == VALID_STAMP_ID
        assert result["can_upload"] is True
        assert len(result["errors"]) == 0
        assert result["status"]["exists"] is True
        assert result["status"]["local"] is True
        assert result["status"]["usable"] is True

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_not_found_stamp(self, mock_get_stamps):
        """Should return can_upload=False with NOT_FOUND error."""
        mock_get_stamps.return_value = []

        result = await get_stamp_health_check(NONEXISTENT_STAMP_ID)

        assert result["can_upload"] is False
        assert len(result["errors"]) == 1
        assert result["errors"][0]["code"] == "NOT_FOUND"
        assert result["status"]["exists"] is False

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_not_local_stamp(self, mock_get_stamps):
        """Should return can_upload=False with NOT_LOCAL error."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, local=False)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["can_upload"] is False
        assert any(e["code"] == "NOT_LOCAL" for e in result["errors"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_expired_stamp(self, mock_get_stamps):
        """Should return can_upload=False with EXPIRED error."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, batch_ttl=0)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["can_upload"] is False
        assert any(e["code"] == "EXPIRED" for e in result["errors"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_not_usable_stamp(self, mock_get_stamps):
        """Should return can_upload=False with NOT_USABLE error."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, usable=False)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["can_upload"] is False
        assert any(e["code"] == "NOT_USABLE" for e in result["errors"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_full_stamp(self, mock_get_stamps):
        """Should return can_upload=False with FULL error."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=100.0)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["can_upload"] is False
        assert any(e["code"] == "FULL" for e in result["errors"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_low_ttl_warning(self, mock_get_stamps):
        """Should return warning for low TTL."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, batch_ttl=1800)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["can_upload"] is True  # Still usable
        assert any(w["code"] == "LOW_TTL" for w in result["warnings"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_nearly_full_warning(self, mock_get_stamps):
        """Should return warning for nearly full stamp."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=97.0)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["can_upload"] is True  # Still usable
        assert any(w["code"] == "NEARLY_FULL" for w in result["warnings"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_high_utilization_warning(self, mock_get_stamps):
        """Should return warning for high utilization."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=85.0)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["can_upload"] is True
        assert any(w["code"] == "HIGH_UTILIZATION" for w in result["warnings"])

    @pytest.mark.asyncio
    @patch("app.services.swarm_api.get_all_stamps_processed")
    async def test_multiple_errors(self, mock_get_stamps):
        """Should return multiple errors when multiple issues exist."""
        # Stamp that is not local AND not usable
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, local=False, usable=False)]

        result = await get_stamp_health_check(VALID_STAMP_ID)

        assert result["can_upload"] is False
        assert len(result["errors"]) >= 1  # At least NOT_LOCAL


# =============================================================================
# /stamps/{stamp_id}/check Endpoint Tests
# =============================================================================

class TestStampCheckEndpoint:
    """Tests for the /stamps/{stamp_id}/check endpoint."""

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_check_healthy_stamp(self, mock_get_stamps):
        """Should return 200 with can_upload=True for healthy stamp."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID)]

        response = client.get(f"/api/v1/stamps/{VALID_STAMP_ID}/check")

        assert response.status_code == 200
        data = response.json()
        assert data["stamp_id"] == VALID_STAMP_ID
        assert data["can_upload"] is True
        assert len(data["errors"]) == 0

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_check_not_found_stamp(self, mock_get_stamps):
        """Should return 200 with can_upload=False for not found stamp."""
        mock_get_stamps.return_value = []

        response = client.get(f"/api/v1/stamps/{NONEXISTENT_STAMP_ID}/check")

        assert response.status_code == 200
        data = response.json()
        assert data["can_upload"] is False
        assert any(e["code"] == "NOT_FOUND" for e in data["errors"])

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_check_stamp_with_warnings(self, mock_get_stamps):
        """Should return warnings in response."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=85.0)]

        response = client.get(f"/api/v1/stamps/{VALID_STAMP_ID}/check")

        assert response.status_code == 200
        data = response.json()
        assert data["can_upload"] is True
        assert len(data["warnings"]) > 0
        assert "status" in data
        assert data["status"]["utilizationPercent"] == 85.0

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_check_stamp_not_usable(self, mock_get_stamps):
        """Should show NOT_USABLE error with propagation suggestion."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, usable=False)]

        response = client.get(f"/api/v1/stamps/{VALID_STAMP_ID}/check")

        assert response.status_code == 200
        data = response.json()
        assert data["can_upload"] is False
        not_usable_error = next(e for e in data["errors"] if e["code"] == "NOT_USABLE")
        assert "30-90" in not_usable_error["suggestion"] or "propagat" in not_usable_error["message"].lower()


# =============================================================================
# Integration Tests - Upload with validate_stamp=True
# =============================================================================

class TestUploadWithValidation:
    """Tests for upload endpoints with stamp validation enabled."""

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_upload_with_not_local_stamp(self, mock_get_stamps):
        """Should return 400 with structured error for non-local stamp."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, local=False)]

        response = client.post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&validate_stamp=true",
            files={"file": ("test.json", b'{"test": "data"}', "application/json")}
        )

        assert response.status_code == 400
        data = response.json()
        assert "detail" in data
        detail = data["detail"]
        assert detail["code"] == "NOT_LOCAL"
        assert "message" in detail
        assert "suggestion" in detail
        assert detail["stamp_id"] == VALID_STAMP_ID

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_upload_with_not_usable_stamp(self, mock_get_stamps):
        """Should return 400 with propagation delay message."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, usable=False)]

        response = client.post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&validate_stamp=true",
            files={"file": ("test.json", b'{"test": "data"}', "application/json")}
        )

        assert response.status_code == 400
        data = response.json()
        detail = data["detail"]
        assert detail["code"] == "NOT_USABLE"
        # Should mention propagation delay
        assert "30-90" in detail["suggestion"] or "30-90" in detail["message"]

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_upload_with_not_found_stamp(self, mock_get_stamps):
        """Should return 404 with structured error for not found stamp."""
        mock_get_stamps.return_value = []

        response = client.post(
            f"/api/v1/data/?stamp_id={NONEXISTENT_STAMP_ID}&validate_stamp=true",
            files={"file": ("test.json", b'{"test": "data"}', "application/json")}
        )

        assert response.status_code == 404
        data = response.json()
        detail = data["detail"]
        assert detail["code"] == "NOT_FOUND"

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_upload_with_expired_stamp(self, mock_get_stamps):
        """Should return 400 with expired message."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, batch_ttl=0)]

        response = client.post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&validate_stamp=true",
            files={"file": ("test.json", b'{"test": "data"}', "application/json")}
        )

        assert response.status_code == 400
        data = response.json()
        detail = data["detail"]
        assert detail["code"] == "EXPIRED"

    @patch("app.services.swarm_api.get_all_stamps_processed")
    def test_upload_with_full_stamp(self, mock_get_stamps):
        """Should return 400 with full stamp message."""
        mock_get_stamps.return_value = [make_stamp(batch_id=VALID_STAMP_ID, utilization_percent=100.0)]

        response = client.post(
            f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&validate_stamp=true",
            files={"file": ("test.json", b'{"test": "data"}', "application/json")}
        )

        assert response.status_code == 400
        data = response.json()
        detail = data["detail"]
        assert detail["code"] == "FULL"


# =============================================================================
# Full batch vs. not-yet-usable batch, from raw Bee data (#819)
# =============================================================================
#
# These mock one layer below get_all_stamps_processed, so the real processing
# runs. That processing marks a full batch usable=False (unusableReason
# "full") although Bee lists it usable:true; Bee lists usable:false only while
# a batch is still activating (fewer than 10 blocks old). A failed upload on a
# full batch used to be reported as NOT_USABLE ("wait 30-90 seconds").

import io
import tarfile
from unittest.mock import AsyncMock

import httpx2

# depth 20, bucketDepth 16 -> 2^4 = 16 buckets; utilization 16 is 100%.
_DEPTH = 20
_BUCKET_DEPTH = 16
_FULL_UTILIZATION = 16
_HALF_UTILIZATION = 8


def _bee_batches(batch_ttl=86400):
    """Bee's network-wide /batches listing with one batch."""
    return [{
        "batchID": VALID_STAMP_ID,
        "value": "100000000",
        "start": 1000,
        "owner": "0" * 40,
        "depth": _DEPTH,
        "bucketDepth": _BUCKET_DEPTH,
        "immutable": False,
        "batchTTL": batch_ttl,
    }]


def _bee_local_stamps(usable=True, utilization=_HALF_UTILIZATION, batch_ttl=86400):
    """Bee's /stamps listing (batches this node owns) with one batch."""
    return [{
        "batchID": VALID_STAMP_ID,
        "utilization": utilization,
        "usable": usable,
        "label": "",
        "depth": _DEPTH,
        "amount": "100000000",
        "bucketDepth": _BUCKET_DEPTH,
        "blockNumber": 1000,
        "immutableFlag": False,
        "exists": True,
        "batchTTL": batch_ttl,
    }]


def _patch_bee(usable=True, utilization=_HALF_UTILIZATION, batch_ttl=86400):
    """Patch the two raw Bee listings get_all_stamps_processed reads."""
    batches = patch("app.services.swarm_api.get_all_stamps",
                    new=AsyncMock(return_value=_bee_batches(batch_ttl)))
    local = patch("app.services.swarm_api.get_local_stamps",
                  new=AsyncMock(return_value=_bee_local_stamps(usable, utilization, batch_ttl)))
    return batches, local


FULL_AT_BEE = dict(usable=True, utilization=_FULL_UTILIZATION)
ACTIVATING_AT_BEE = dict(usable=False, utilization=0)
FULL_AND_ACTIVATING_AT_BEE = dict(usable=False, utilization=_FULL_UTILIZATION)
HEALTHY_AT_BEE = dict(usable=True, utilization=_HALF_UTILIZATION)
# Bee lists it not usable and its TTL is under 60 s: the gateway records
# unusableReason "expiring_soon" (it derives a reason only when Bee gives
# none, the batch is full, or Bee says usable:false).
EXPIRING_SOON_AT_BEE = dict(usable=False, utilization=_HALF_UTILIZATION, batch_ttl=30)


class TestFullBatchFromBeeData:
    """check_upload_failure_reason, validate_stamp_for_upload and /check (#819)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bee,expected", [
        (FULL_AT_BEE, "FULL"),
        (FULL_AND_ACTIVATING_AT_BEE, "FULL"),
        (ACTIVATING_AT_BEE, "NOT_USABLE"),
    ])
    async def test_failure_reason(self, bee, expected):
        batches, local = _patch_bee(**bee)
        with batches, local:
            result = await check_upload_failure_reason(VALID_STAMP_ID, "timed out")
        assert result is not None
        assert result["code"] == expected

    @pytest.mark.asyncio
    async def test_failure_reason_healthy_batch_is_unknown(self):
        """A Bee timeout on a batch that is neither full nor new has no stamp cause."""
        batches, local = _patch_bee(**HEALTHY_AT_BEE)
        with batches, local:
            assert await check_upload_failure_reason(VALID_STAMP_ID, "timed out") is None

    @pytest.mark.asyncio
    async def test_failure_reason_derived_unusable_is_not_not_usable(self):
        """A batch the gateway, not Bee, marks unusable (expires within 60 s) is
        not reported as "wait 30-90 seconds"; no code describes it better than
        the plain 502."""
        batches, local = _patch_bee(**EXPIRING_SOON_AT_BEE)
        with batches, local:
            assert await check_upload_failure_reason(VALID_STAMP_ID, "timed out") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bee,expected", [
        (FULL_AT_BEE, "FULL"),
        (FULL_AND_ACTIVATING_AT_BEE, "FULL"),
        (ACTIVATING_AT_BEE, "NOT_USABLE"),
        # Derived causes other than full keep blocking as before.
        (EXPIRING_SOON_AT_BEE, "NOT_USABLE"),
    ])
    async def test_validate_stamp_for_upload(self, bee, expected):
        batches, local = _patch_bee(**bee)
        with batches, local, pytest.raises(StampValidationError) as exc_info:
            await validate_stamp_for_upload(VALID_STAMP_ID)
        assert exc_info.value.code == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bee,expected", [
        (FULL_AT_BEE, ["FULL"]),
        (FULL_AND_ACTIVATING_AT_BEE, ["FULL"]),
        (ACTIVATING_AT_BEE, ["NOT_USABLE"]),
        (EXPIRING_SOON_AT_BEE, ["NOT_USABLE"]),
        (HEALTHY_AT_BEE, []),
    ])
    async def test_health_check(self, bee, expected):
        batches, local = _patch_bee(**bee)
        with batches, local:
            result = await get_stamp_health_check(VALID_STAMP_ID)
        assert [e["code"] for e in result["errors"]] == expected
        assert result["can_upload"] is (expected == [])


def _tar_bytes():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        data = b"content"
        info = tarfile.TarInfo(name="file.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _post_data():
    return client.post(
        f"/api/v1/data/?stamp_id={VALID_STAMP_ID}",
        files={"file": ("test.json", b'{"test": "data"}', "application/json")},
    )


def _post_manifest():
    return client.post(
        f"/api/v1/data/manifest?stamp_id={VALID_STAMP_ID}",
        files={"file": ("files.tar", io.BytesIO(_tar_bytes()), "application/x-tar")},
    )


_ROUTES = [
    pytest.param("app.api.endpoints.data.upload_data_to_swarm", _post_data, id="data"),
    pytest.param("app.api.endpoints.data.upload_collection_to_swarm", _post_manifest, id="manifest"),
]


class TestUploadTimeoutOnFullBatch:
    """A Bee timeout on either upload route, diagnosed from raw Bee data (#819)."""

    @pytest.mark.parametrize("upload_target,post", _ROUTES)
    @pytest.mark.parametrize("bee,expected_code", [
        (FULL_AT_BEE, "FULL"),
        (ACTIVATING_AT_BEE, "NOT_USABLE"),
    ])
    def test_stamp_cause_is_400(self, upload_target, post, bee, expected_code):
        batches, local = _patch_bee(**bee)
        with batches, local, patch(upload_target, side_effect=httpx2.ReadTimeout("timed out")):
            response = post()
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == expected_code

    @pytest.mark.parametrize("upload_target,post", _ROUTES)
    @pytest.mark.parametrize("bee", [HEALTHY_AT_BEE, EXPIRING_SOON_AT_BEE])
    def test_no_stamp_cause_is_plain_502(self, upload_target, post, bee):
        batches, local = _patch_bee(**bee)
        with batches, local, patch(upload_target, side_effect=httpx2.ReadTimeout("timed out")):
            response = post()
        assert response.status_code == 502

    def test_validate_stamp_refuses_full_batch_as_full(self):
        batches, local = _patch_bee(**FULL_AT_BEE)
        with batches, local, patch("app.api.endpoints.data.upload_data_to_swarm") as upload:
            response = client.post(
                f"/api/v1/data/?stamp_id={VALID_STAMP_ID}&validate_stamp=true",
                files={"file": ("test.json", b'{"test": "data"}', "application/json")},
            )
        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "FULL"
        upload.assert_not_called()
