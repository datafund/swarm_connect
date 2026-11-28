"""The notary signer refuses the example key printed in the documentation,
and the documentation no longer prints a usable key."""
import re
from pathlib import Path

import pytest

from app.services.signing import SigningService, SigningServiceError

PUBLISHED_EXAMPLE_KEY = "1234567890abcdef" * 4
GUIDE = Path(__file__).resolve().parents[1] / "docs" / "notary-guide.md"


@pytest.mark.parametrize("key", [PUBLISHED_EXAMPLE_KEY, "0x" + PUBLISHED_EXAMPLE_KEY,
                                 PUBLISHED_EXAMPLE_KEY.upper()])
def test_the_published_example_key_is_refused(key):
    with pytest.raises(SigningServiceError):
        SigningService(key)


def test_the_guide_prints_no_complete_private_key():
    text = GUIDE.read_text()
    assert not re.search(r"NOTARY_PRIVATE_KEY=(0x)?[0-9a-fA-F]{64}\b", text)
