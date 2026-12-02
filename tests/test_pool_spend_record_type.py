"""The pool's hourly spend record must be a list; anything else is unreadable.

An object where the list of spend times belongs iterated as an empty list, so
the loader granted a full fresh hour and the next spend saved over the file.
Only a missing file means no spending in the last hour.
"""
import json

import pytest

from app.core.config import settings
from app.services.stamp_pool import StampPoolManager


@pytest.mark.parametrize("content", ["{}", '{"2026-01-01T00:00:00+00:00": 1}'])
def test_spend_record_of_the_wrong_type_pauses_pool_spending(tmp_path, monkeypatch, content):
    monkeypatch.setattr(settings, "STAMP_POOL_MAX_PURCHASES_PER_HOUR", 3)
    path = tmp_path / "pool_state_spend_times.json"
    path.write_text(content)
    mgr = StampPoolManager(state_file=str(tmp_path / "pool_state.json"))
    assert mgr.spend_times_unreadable()
    assert mgr._spend_budget_remaining() == 0
    assert mgr._reserve_spend_slot() is None
    assert path.read_text() == content


def test_a_valid_spend_record_is_still_read(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(settings, "STAMP_POOL_MAX_PURCHASES_PER_HOUR", 3)
    path = tmp_path / "pool_state_spend_times.json"
    path.write_text(json.dumps([datetime.now(timezone.utc).isoformat()]))
    mgr = StampPoolManager(state_file=str(tmp_path / "pool_state.json"))
    assert not mgr.spend_times_unreadable()
    assert mgr._spend_budget_remaining() == 2
