"""With the notary enabled, the gateway refuses to start without a usable key (#779).

The key used to be loaded on the first notary request, so a missing, malformed
or published-example key let the gateway start. With a malformed or published
key, /notary/info and sign=notary uploads then answered 500; with no key,
/notary/info said available: false and sign=notary answered 400
NOTARY_NOT_CONFIGURED. The lifespan and the deploy check
(`python -m app.x402.check_config`) now run validate_notary_config(), which
builds the signer the same way get_signing_service() does. Its messages name
the setting, never the value: the deploy log is public.
"""
import asyncio
import logging

import pytest
from eth_account import Account
from fastapi.testclient import TestClient

from app import main
from app.core.config import settings
from app.services import provenance, signing
from app.x402 import check_config
from tests.test_x402_check_config import run_check

PREFIX = "Refusing to start with notary enabled: "

# Generated for this run, never written down.
VALID_PLANTED = Account.create().key.hex().removeprefix("0x")
# The retired docs/notary-guide.md example, refused by digest (#764).
PUBLISHED_PLANTED = "1234567890abcdef" * 4
MALFORMED_PLANTED = {
    "not hex": "zz" * 32,
    "too long": "ab" * 33,
    "zero": "0" * 64,
    "blank": "   ",
    "inner space": VALID_PLANTED[:30] + " " + VALID_PLANTED[31:],
    # eth_account's UnicodeEncodeError quotes the character and its position.
    "non-ascii": "ab" * 31 + "a\u00e9",
    "nbsp": "ab" * 31 + "a\u00a0",
}


@pytest.fixture
def notary(monkeypatch):
    """Notary on, x402 off, and no cached signer from another test."""
    monkeypatch.setattr(settings, "NOTARY_ENABLED", True)
    monkeypatch.setattr(settings, "X402_ENABLED", False)
    monkeypatch.setattr(signing, "_signing_service", None)
    monkeypatch.setattr(provenance, "_provenance_service", None)
    return monkeypatch


def _start(monkeypatch):
    """Enter the lifespan with everything after the checks recorded, not run."""
    started = []

    async def init_client():
        started.append("http client")
        raise RuntimeError("stop after the checks")

    monkeypatch.setattr("app.services.http_client.init_client", init_client)

    async def run():
        async with main.lifespan(main.app):
            pass

    with pytest.raises(RuntimeError) as exc:
        asyncio.run(run())
    return str(exc.value), started


def _assert_no_key(text, value):
    for ch in {c for c in value if not c.isascii()}:
        assert ch not in text
        assert ascii(ch)[1:-1] not in text          # '\\xe9', as a repr shows it
        assert ascii(ascii(ch))[2:-2] not in text   # '\\\\xe9', a repr of a repr
    value = value.strip().removeprefix("0x")
    if len(value) >= 8:
        assert value.lower() not in text.lower()
        assert value[:8].lower() not in text.lower()   # not even a prefix


def _refused(monkeypatch, caplog, value):
    monkeypatch.setattr(settings, "NOTARY_PRIVATE_KEY", value)
    with caplog.at_level(logging.DEBUG):
        msg, started = _start(monkeypatch)
    assert msg.startswith(PREFIX), msg
    assert started == [], "startup went on past a refused notary key"
    _assert_no_key(msg, value or "")
    _assert_no_key(caplog.text, value or "")
    return msg


# --- startup refusals ---------------------------------------------------------

@pytest.mark.parametrize("value", [None, ""])
def test_startup_refuses_a_missing_key(notary, caplog, value):
    msg = _refused(notary, caplog, value)
    assert "NOTARY_PRIVATE_KEY is not set" in msg


@pytest.mark.parametrize("name", sorted(MALFORMED_PLANTED))
def test_startup_refuses_a_malformed_key(notary, caplog, name):
    msg = _refused(notary, caplog, MALFORMED_PLANTED[name])
    assert "NOTARY_PRIVATE_KEY is malformed" in msg
    # Shorter keys are zero-padded and accepted, so "up to", not "exactly".
    assert "up to 64 hexadecimal characters" in msg


@pytest.mark.parametrize("value", [PUBLISHED_PLANTED, "0x" + PUBLISHED_PLANTED.upper()],
                         ids=["plain", "0x upper"])
def test_startup_refuses_the_published_example_key(notary, caplog, value):
    msg = _refused(notary, caplog, value)
    assert "NOTARY_PRIVATE_KEY is a key that was published as a documentation example" in msg


def test_the_refusal_carries_no_chained_exception(notary):
    """uvicorn prints the traceback; a chained eth_account error would go with it."""
    notary.setattr(settings, "NOTARY_PRIVATE_KEY", MALFORMED_PLANTED["not hex"])
    with pytest.raises(RuntimeError) as exc:
        signing.validate_notary_config()
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert exc.value.__suppress_context__


@pytest.mark.parametrize("name", sorted(MALFORMED_PLANTED))
def test_the_lazy_signer_error_and_log_carry_no_key_text(notary, caplog, name):
    """The signer itself, as /notary/info and sign=notary build it, and as the
    deploy check builds it (its log line reaches the public deploy log)."""
    value = MALFORMED_PLANTED[name]
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(signing.SigningServiceError) as exc:
            signing.SigningService(value)
    assert str(exc.value).startswith("Invalid private key")
    assert exc.value.__cause__ is None and exc.value.__suppress_context__
    _assert_no_key(str(exc.value), value)
    _assert_no_key(caplog.text, value)


# --- startup goes on ----------------------------------------------------------

@pytest.mark.parametrize("spelling", ["plain", "0x"])
def test_a_valid_key_starts_and_signs_as_before(notary, spelling):
    value = VALID_PLANTED if spelling == "plain" else "0x" + VALID_PLANTED
    notary.setattr(settings, "NOTARY_PRIVATE_KEY", value)
    with TestClient(main.app) as client:
        info = client.get("/api/v1/notary/info").json()
    assert info["available"] is True
    assert info["address"] == Account.from_key("0x" + VALID_PLANTED).address


@pytest.mark.parametrize("value", [None, "", MALFORMED_PLANTED["not hex"]],
                         ids=["none", "empty", "malformed"])
def test_notary_disabled_starts_whatever_the_key(notary, value):
    notary.setattr(settings, "NOTARY_ENABLED", False)
    notary.setattr(settings, "NOTARY_PRIVATE_KEY", value)
    with TestClient(main.app) as client:
        assert client.get("/").status_code == 200


PARITY = {
    "none": None, "empty": "", "valid": VALID_PLANTED, "valid 0x": "0x" + VALID_PLANTED,
    "valid upper": VALID_PLANTED.upper(), "valid unpadded": ("00" + VALID_PLANTED[2:]).lstrip("0"),
    "published": PUBLISHED_PLANTED, **MALFORMED_PLANTED,
}


@pytest.mark.parametrize("name", sorted(PARITY))
def test_startup_refuses_exactly_what_the_lazy_signer_cannot_use(notary, name):
    """Parity: the startup check reads the same setting through the same
    constructor as get_signing_service(), so the two cannot disagree."""
    notary.setattr(settings, "NOTARY_PRIVATE_KEY", PARITY[name])
    try:
        lazy_usable = signing.get_signing_service().is_configured
    except signing.SigningServiceError:
        lazy_usable = False
    try:
        signing.validate_notary_config()
        starts = True
    except RuntimeError:
        starts = False
    assert starts == lazy_usable


def test_a_valid_key_is_not_cached_by_the_check(notary):
    """The signer is still built lazily, on the first notary request, as before."""
    notary.setattr(settings, "NOTARY_PRIVATE_KEY", VALID_PLANTED)
    signing.validate_notary_config()
    assert signing._signing_service is None


# --- the deploy check ---------------------------------------------------------

X402_OFF = {"X402_ENABLED": "false"}


@pytest.mark.parametrize("value,reason", [
    ("", "NOTARY_PRIVATE_KEY is not set"),
    (MALFORMED_PLANTED["not hex"], "NOTARY_PRIVATE_KEY is malformed"),
    (MALFORMED_PLANTED["non-ascii"], "NOTARY_PRIVATE_KEY is malformed"),
    (MALFORMED_PLANTED["nbsp"], "NOTARY_PRIVATE_KEY is malformed"),
    (PUBLISHED_PLANTED, "NOTARY_PRIVATE_KEY is a key that was published as a documentation example"),
], ids=["missing", "malformed", "non-ascii", "nbsp", "published"])
def test_the_deploy_check_refuses_like_startup(tmp_path, value, reason):
    code, out = run_check(tmp_path, {**X402_OFF, "NOTARY_ENABLED": "true",
                                     "NOTARY_PRIVATE_KEY": value})
    assert code == check_config.EXIT_REFUSED, out
    # The refusal line itself: the signer's own log line goes to the output too.
    assert "notary configuration check failed: " + PREFIX + reason in out
    _assert_no_key(out, value)


def test_the_deploy_check_passes_a_valid_key(tmp_path):
    code, out = run_check(tmp_path, {**X402_OFF, "NOTARY_ENABLED": "true",
                                     "NOTARY_PRIVATE_KEY": VALID_PLANTED})
    assert code == check_config.EXIT_OK, out
    assert "notary configuration OK: notary enabled" in out
    _assert_no_key(out, VALID_PLANTED)
    # The address is public, but the check has no reason to print it.
    assert Account.from_key("0x" + VALID_PLANTED).address.lower() not in out.lower()


def test_the_deploy_check_passes_notary_disabled_without_a_key(tmp_path):
    code, out = run_check(tmp_path, {**X402_OFF, "NOTARY_ENABLED": "false",
                                     "NOTARY_PRIVATE_KEY": None})
    assert code == check_config.EXIT_OK, out
    assert "notary configuration OK: notary disabled" in out


def test_the_deploy_check_is_the_startup_check(notary, capsys):
    """Same function, not a copy."""
    calls = []

    def fake():
        calls.append(1)
        raise RuntimeError(PREFIX + "from the startup check")

    notary.setattr(signing, "validate_notary_config", fake)
    assert check_config.main() == check_config.EXIT_REFUSED
    assert calls == [1]
    assert "from the startup check" in capsys.readouterr().err


def test_an_unexpected_notary_error_is_not_a_refusal_and_shows_no_text(notary, capsys):
    def broken():
        raise ValueError(MALFORMED_PLANTED["not hex"])

    notary.setattr(signing, "validate_notary_config", broken)
    code = check_config.main()
    assert code not in (check_config.EXIT_OK, check_config.EXIT_REFUSED)
    err = capsys.readouterr().err
    assert "notary configuration check could not run: ValueError" in err
    assert MALFORMED_PLANTED["not hex"] not in err


def test_an_x402_refusal_still_comes_first(notary, capsys):
    notary.setattr(settings, "NOTARY_PRIVATE_KEY", None)
    notary.setattr(signing, "validate_notary_config", lambda: pytest.fail("not reached"))

    def refuse():
        raise RuntimeError(check_config.REFUSAL_PREFIX + ": test")

    from app.x402 import facilitator
    notary.setattr(facilitator, "validate_x402_config", refuse)
    assert check_config.main() == check_config.EXIT_REFUSED
    assert "x402 configuration check failed" in capsys.readouterr().err
