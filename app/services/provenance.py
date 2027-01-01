# app/services/provenance.py
"""
Document processing service for provenance signing.

Validates JSON documents and adds notary signatures with timestamps.
"""
import io
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.json_depth import json_depth_within
from app.services.signing import (
    SigningService,
    SigningServiceError,
    NotConfiguredError,
    get_signing_service
)

logger = logging.getLogger(__name__)


class ProvenanceError(Exception):
    """Base exception for provenance service errors."""
    pass


class DocumentValidationError(ProvenanceError):
    """Raised when document validation fails."""
    pass


class DocumentTooDeepError(DocumentValidationError):
    """Raised when a document nests objects and arrays too deeply (#695)."""

    def __init__(self, max_depth: int):
        super().__init__(
            f"Document nests objects and arrays too deeply. "
            f"Maximum depth is {max_depth} levels."
        )


class SignedDocumentTooLargeError(ProvenanceError):
    """Raised when the signed document would be larger than max_bytes (#778)."""

    def __init__(self, max_bytes: int):
        super().__init__(f"Signed document exceeds {max_bytes} bytes.")
        self.max_bytes = max_bytes


class NotaryNotEnabledError(ProvenanceError):
    """Raised when notary signing is not enabled."""
    pass


@dataclass
class NotarySignature:
    """Represents a notary signature on a document."""
    type: str  # "notary"
    signer: str  # Ethereum address
    timestamp: str  # ISO 8601
    data_hash: str  # SHA-256 of data field
    signature: str  # EIP-191 signature
    hashed_fields: List[str]  # Fields that were hashed to create data_hash
    signed_message_format: str  # Format of the EIP-191 signed message


@dataclass
class SignedDocument:
    """A document with notary signature added."""
    original_data: Any  # The original "data" field content
    signatures: List[Dict[str, Any]]  # Array of signatures including the new one
    raw_json: str  # The complete signed document as JSON string


class ProvenanceService:
    """
    Service for document validation and notary signing.

    Expected input document format:
    {
        "data": { ... },           // Required: content to be signed
        "signatures": [ ... ]      // Optional: existing signatures
    }

    Output document format:
    {
        "data": { ... },
        "signatures": [
            ...,                   // Existing signatures preserved
            {
                "type": "notary",
                "signer": "0x...",
                "timestamp": "2026-01-21T14:00:00Z",
                "data_hash": "abc123...",
                "signature": "def456...",
                "hashed_fields": ["data"],
                "signed_message_format": "{data_hash}|{timestamp}"
            }
        ]
    }
    """

    def __init__(self, signing_service: Optional[SigningService] = None):
        """
        Initialize the provenance service.

        Args:
            signing_service: Optional SigningService instance. If None, uses singleton.
        """
        self._signing_service = signing_service or get_signing_service()

    @property
    def is_available(self) -> bool:
        """Check if provenance signing is available."""
        return settings.NOTARY_ENABLED and self._signing_service.is_configured

    @property
    def notary_address(self) -> Optional[str]:
        """Get the notary public address."""
        return self._signing_service.public_address if self._signing_service.is_configured else None

    def validate_document(self, raw_content: bytes) -> Tuple[Dict[str, Any], Any]:
        """
        Validate a document for signing.

        Args:
            raw_content: Raw bytes of the document

        Returns:
            Tuple of (parsed_document, data_field_value)

        Raises:
            DocumentValidationError: If document is invalid
        """
        # Refuse a deeply nested document before parsing it: json.loads
        # recurses once per level and raises RecursionError at a depth that
        # depends on the interpreter, which answered 500 (#695). The bytes
        # can be checked before decoding: UTF-8 never puts a bracket, quote
        # or backslash byte inside a multi-byte character.
        max_depth = settings.NOTARY_MAX_JSON_DEPTH
        if not json_depth_within(raw_content, max_depth):
            raise DocumentTooDeepError(max_depth)

        # Parse JSON
        try:
            content_str = raw_content.decode('utf-8')
            document = json.loads(content_str)
        except UnicodeDecodeError as e:
            raise DocumentValidationError(f"Document must be valid UTF-8: {e}")
        except json.JSONDecodeError as e:
            raise DocumentValidationError(f"Document must be valid JSON: {e}")
        except RecursionError:
            # Fallback only: the check above should already have refused it.
            raise DocumentTooDeepError(max_depth)

        # Check for required "data" field
        if not isinstance(document, dict):
            raise DocumentValidationError("Document must be a JSON object")

        if "data" not in document:
            raise DocumentValidationError("Document must have a 'data' field")

        # Validate signatures field if present
        if "signatures" in document:
            if not isinstance(document["signatures"], list):
                raise DocumentValidationError("'signatures' field must be an array")

        # Log guidance for SWIP compliance (non-blocking)
        swip_fields = ["content_hash", "provenance_standard", "encryption", "stamp_id"]
        missing_swip = [f for f in swip_fields if f not in document]
        if missing_swip:
            logger.debug(
                f"Document missing optional SWIP fields: {missing_swip}. "
                "Consider using SWIP-37 compliant structure for future compatibility."
            )

        return document, document["data"]

    def sign_document(
        self,
        raw_content: bytes,
        timestamp: Optional[datetime] = None,
        max_bytes: Optional[int] = None
    ) -> SignedDocument:
        """
        Sign a document with the notary key.

        Args:
            raw_content: Raw bytes of the JSON document
            timestamp: Optional timestamp. If None, uses current UTC time.
            max_bytes: Optional limit on the signed document's UTF-8 size.
                Writing stops as soon as it is passed, so a document that
                grows far beyond it when indented is never built in full.

        Returns:
            SignedDocument with notary signature added

        Raises:
            NotaryNotEnabledError: If notary signing is not enabled
            DocumentValidationError: If document is invalid
            SigningServiceError: If signing fails
            SignedDocumentTooLargeError: If the signed document is over max_bytes
        """
        if not settings.NOTARY_ENABLED:
            raise NotaryNotEnabledError("Notary signing is not enabled. Set NOTARY_ENABLED=true.")

        if not self._signing_service.is_configured:
            raise NotConfiguredError("Notary signing is not configured. Set NOTARY_PRIVATE_KEY.")

        # Validate document
        document, data_value = self.validate_document(raw_content)

        # Serialize the data field for signing (canonical JSON)
        try:
            data_bytes = json.dumps(data_value, sort_keys=True, separators=(',', ':')).encode('utf-8')
        except RecursionError:
            # Fallback, as in validate_document: the depth limit keeps this
            # far from the recursion limit (#695).
            raise DocumentTooDeepError(settings.NOTARY_MAX_JSON_DEPTH)

        # Sign the data
        data_hash, timestamp_iso, signature, signer = self._signing_service.sign_with_timestamp(
            data_bytes,
            timestamp
        )

        # Create signature entry
        notary_signature = {
            "type": "notary",
            "signer": signer,
            "timestamp": timestamp_iso,
            "data_hash": data_hash,
            "signature": signature,
            "hashed_fields": ["data"],  # Fields that were hashed to create data_hash
            "signed_message_format": "{data_hash}|{timestamp}"  # Actual EIP-191 signed message
        }

        # Get existing signatures or create empty array
        existing_signatures = document.get("signatures", [])

        # Create output document - preserve all original fields, update signatures
        output_document = document.copy()
        output_document["signatures"] = existing_signatures + [notary_signature]

        # Serialize to JSON. With indent, the encoder is the pure-Python one,
        # which recurses once per level: the same fallback (#695).
        try:
            output_json = _dumps_indented(output_document, max_bytes)
        except RecursionError:
            raise DocumentTooDeepError(settings.NOTARY_MAX_JSON_DEPTH)

        logger.info(f"Signed document with hash {data_hash[:16]}... at {timestamp_iso}")

        return SignedDocument(
            original_data=data_value,
            signatures=output_document["signatures"],
            raw_json=output_json
        )

    def verify_notary_signature(
        self,
        raw_content: bytes,
        expected_signer: Optional[str] = None
    ) -> Tuple[bool, Optional[str]]:
        """
        Verify a notary signature on a document.

        Args:
            raw_content: Raw bytes of the signed document
            expected_signer: Optional expected signer address. If None, uses current notary.

        Returns:
            Tuple of (is_valid, error_message)
        """
        try:
            document, data_value = self.validate_document(raw_content)
        except DocumentValidationError as e:
            return False, str(e)

        signatures = document.get("signatures", [])
        if not signatures:
            return False, "No signatures found in document"

        # Find notary signature
        notary_sigs = [s for s in signatures if s.get("type") == "notary"]
        if not notary_sigs:
            return False, "No notary signature found in document"

        # Verify the most recent notary signature
        sig = notary_sigs[-1]

        # Get expected signer
        signer_to_check = expected_signer or self.notary_address
        if not signer_to_check:
            return False, "No expected signer address available"

        # Check signer matches
        if sig.get("signer", "").lower() != signer_to_check.lower():
            return False, f"Signer mismatch: expected {signer_to_check}, got {sig.get('signer')}"

        # Re-hash the data field
        data_bytes = json.dumps(data_value, sort_keys=True, separators=(',', ':')).encode('utf-8')
        computed_hash = SigningService.hash_data(data_bytes)

        # Check hash matches
        if computed_hash != sig.get("data_hash"):
            return False, f"Data hash mismatch: document may have been modified"

        # Verify signature
        is_valid = SigningService.verify_signature(
            sig.get("data_hash", ""),
            sig.get("timestamp", ""),
            sig.get("signature", ""),
            signer_to_check
        )

        if not is_valid:
            return False, "Signature verification failed"

        return True, None


def _dumps_indented(document: Any, max_bytes: Optional[int]) -> str:
    """json.dumps(document, indent=2), stopped once it passes max_bytes (#778).

    Indenting can make a document many times larger than the request that
    carried it (a deeply nested array gains two spaces per level on every
    line), so the size is checked while writing rather than after. The chunks
    are exactly the ones json.dumps joins, so the output is byte-identical.
    ensure_ascii is on (the json.dumps default), so every character is one
    UTF-8 byte and the character count is the stored size.
    """
    out = io.StringIO()
    size = 0
    for chunk in json.JSONEncoder(indent=2).iterencode(document):
        size += len(chunk)
        if max_bytes is not None and size > max_bytes:
            raise SignedDocumentTooLargeError(max_bytes)
        out.write(chunk)
    return out.getvalue()


# Singleton instance (lazy initialization)
_provenance_service: Optional[ProvenanceService] = None


def get_provenance_service() -> ProvenanceService:
    """
    Get the provenance service singleton.

    Returns:
        ProvenanceService instance
    """
    global _provenance_service
    if _provenance_service is None:
        _provenance_service = ProvenanceService()
    return _provenance_service
