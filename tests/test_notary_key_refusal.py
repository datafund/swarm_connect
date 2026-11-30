"""The notary signer refuses the example key printed in the documentation,
and the documentation no longer prints a usable key."""
import hashlib
import re
from pathlib import Path

import pytest

from app.services import signing
from app.services.signing import SigningService, SigningServiceError

# The retired NOTARY_PRIVATE_KEY example from docs/notary-guide.md. It is built
# here only as test input; the loader keeps its SHA-256 digest, not the key.
PUBLISHED_EXAMPLE_KEY = "1234567890abcdef" * 4
GUIDE = Path(__file__).resolve().parents[1] / "docs" / "notary-guide.md"
SIGNING_SOURCE = Path(signing.__file__).read_text()


@pytest.mark.parametrize("key", [PUBLISHED_EXAMPLE_KEY, "0x" + PUBLISHED_EXAMPLE_KEY,
                                 PUBLISHED_EXAMPLE_KEY.upper(),
                                 "0x" + PUBLISHED_EXAMPLE_KEY.upper()])
def test_the_published_example_key_is_refused(key):
    with pytest.raises(SigningServiceError):
        SigningService(key)


def test_the_signing_code_does_not_contain_the_example_key():
    """A regression guard, not a test of the refusal: it passes on any version
    of the signing code that never held the key. The tests above prove the
    key is refused."""
    assert PUBLISHED_EXAMPLE_KEY not in SIGNING_SOURCE.lower()
    assert "1234567890abcdef" not in SIGNING_SOURCE.lower()


@pytest.mark.parametrize("spelling", ["full", "0x", "unpadded", "0x-unpadded"])
def test_a_listed_key_is_refused_in_every_spelling_the_loader_accepts(monkeypatch, spelling):
    # The example key has no leading zero, so it has no shorter spelling. A key
    # with leading zeros shows that the digest is taken after the loader
    # removes 0x and pads to 64 characters.
    # raising=False: without the digest list, the loader accepts the key, so
    # the test fails on what the loader does, not on a missing attribute.
    key = "00" + "ab" * 31
    monkeypatch.setattr(signing, "_PUBLISHED_KEY_DIGESTS",
                        frozenset({hashlib.sha256(key.encode()).hexdigest()}), raising=False)
    short = key.lstrip("0")
    given = {"full": key, "0x": "0x" + key, "unpadded": short, "0x-unpadded": "0x" + short}[spelling]
    with pytest.raises(SigningServiceError, match="documentation example"):
        SigningService(given)


def test_an_unlisted_key_still_loads():
    assert SigningService("ab" * 32).public_address


def test_the_guide_prints_no_complete_private_key():
    text = GUIDE.read_text()
    assert not re.search(r"NOTARY_PRIVATE_KEY=(0x)?[0-9a-fA-F]{64}\b", text)
