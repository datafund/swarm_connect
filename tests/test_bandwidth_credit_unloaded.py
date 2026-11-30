"""The prepaid credit ledger is never written before the file on disk is read.

Every write saves the whole ledger. A manager that had not loaded the file (the
app loaded it only while chunk upload was switched on) could still be asked to
issue a token, for example by a replayed credit top-up, and its save replaced
every other account's balance and token with its own single entry. The ledger
is now loaded at startup whatever the feature switch says, and a write on a
manager that has not loaded it reads the file first, refusing if it cannot.
"""
import json

import pytest
from fastapi.testclient import TestClient

from app.core.atomic_io import StateLoadError
from app.core.config import settings
from app.services.bandwidth_credit import BandwidthCreditManager

ALICE, BOB = "0x" + "a" * 40, "0x" + "b" * 40


def _ledger():
    return {
        ALICE: {"balance_bytes": 7_000_000, "total_topped_up_bytes": 7_000_000,
                "updated_at": "2026-01-01T00:00:00+00:00", "token": "tok-alice"},
        BOB: {"balance_bytes": 100_000_000, "total_topped_up_bytes": 100_000_000,
              "updated_at": "2026-01-01T00:00:00+00:00", "token": "tok-bob"},
    }


def test_write_before_load_keeps_other_accounts(tmp_path):
    path = tmp_path / "bandwidth_credit.json"
    path.write_text(json.dumps(_ledger()))
    before = path.read_bytes()

    mgr = BandwidthCreditManager(state_file=str(path))   # never loaded
    assert mgr.issue_token(ALICE) == "tok-alice"
    assert path.read_bytes() == before

    mgr.credit(ALICE, 1000)
    on_disk = json.loads(path.read_text())
    assert on_disk[BOB]["balance_bytes"] == 100_000_000 and on_disk[BOB]["token"] == "tok-bob"
    assert on_disk[ALICE]["balance_bytes"] == 7_001_000


def test_write_before_load_on_an_unreadable_file_is_refused(tmp_path):
    path = tmp_path / "bandwidth_credit.json"
    path.write_text("not json")
    mgr = BandwidthCreditManager(state_file=str(path))
    with pytest.raises(StateLoadError):
        mgr.issue_token(ALICE)
    with pytest.raises(StateLoadError):
        mgr.credit(ALICE, 1000)
    assert path.read_text() == "not json"


def test_ledger_is_loaded_at_startup_with_chunk_upload_off(tmp_path, monkeypatch):
    from app.main import app
    from app.services.bandwidth_credit import bandwidth_credit_manager as mgr
    path = tmp_path / "bandwidth_credit.json"
    path.write_text(json.dumps(_ledger()))
    monkeypatch.setattr(settings, "BANDWIDTH_CREDIT_STATE_FILE", str(path))
    monkeypatch.setattr(settings, "CHUNK_UPLOAD_ENABLED", False)
    monkeypatch.setattr(settings, "STAMP_POOL_ENABLED", False)
    monkeypatch.setattr(settings, "METRICS_ENABLED", False)
    saved = dict(vars(mgr))
    try:
        with TestClient(app):
            assert mgr.resolve_token("tok-bob") == BOB
    finally:
        mgr.__dict__.update(saved)


def test_startup_stops_on_an_unreadable_ledger_with_chunk_upload_off(tmp_path, monkeypatch):
    from app.main import app
    from app.services.bandwidth_credit import bandwidth_credit_manager as mgr
    path = tmp_path / "bandwidth_credit.json"
    path.write_text("not json")
    monkeypatch.setattr(settings, "BANDWIDTH_CREDIT_STATE_FILE", str(path))
    monkeypatch.setattr(settings, "CHUNK_UPLOAD_ENABLED", False)
    monkeypatch.setattr(settings, "STAMP_POOL_ENABLED", False)
    monkeypatch.setattr(settings, "METRICS_ENABLED", False)
    saved = dict(vars(mgr))
    try:
        with pytest.raises(StateLoadError):
            with TestClient(app):
                pass
    finally:
        mgr.__dict__.update(saved)
    assert path.read_text() == "not json"
