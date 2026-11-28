"""A daily spend record that parses but has no usable day or spent is unreadable.

Only a missing file means a fresh day. A record without `day` (or with a day
that is not a date string), or today's record without `spent`, was read as zero
spent with no copy kept, and the next reservation saved over today's record.
It is now refused and kept like any other unreadable spend record.
"""
import json

import pytest

from app.core.config import settings
from app.services import spend_budget
from app.services.spend_budget import GLOBAL_KEY, SpendBudgetTracker


@pytest.mark.parametrize("record", [
    {"spent": {GLOBAL_KEY: 19.5}},                    # no day
    {"day": None, "spent": {GLOBAL_KEY: 19.5}},       # day is not a date string
    {"Day": "TODAY", "spent": {GLOBAL_KEY: 19.5}},    # misspelt day
    {"day": "TODAY", "spnt": {GLOBAL_KEY: 19.5}},     # today, no spent
], ids=["no_day", "null_day", "misspelt_day", "no_spent"])
def test_record_without_day_or_spent_is_refused_and_kept(tmp_path, monkeypatch, record):
    monkeypatch.setattr(settings, "GATEWAY_DAILY_BZZ_CEILING", 20.0)
    body = json.dumps(record).replace("TODAY", spend_budget._today())
    path = tmp_path / "spend.json"
    path.write_text(body)
    tracker = SpendBudgetTracker(state_file=str(path))
    assert tracker.state_unreadable() is True
    hold, info = tracker.reserve_gateway(5.0)
    assert hold is None and info["state_unreadable"]
    assert path.read_text() == body
    backups = list(tmp_path.glob("spend.json.corrupt-*"))
    assert len(backups) == 1 and backups[0].read_text() == body


def test_a_previous_days_record_without_spent_is_still_a_fresh_day(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "GATEWAY_DAILY_BZZ_CEILING", 20.0)
    path = tmp_path / "spend.json"
    path.write_text(json.dumps({"day": "1999-01-01"}))
    tracker = SpendBudgetTracker(state_file=str(path))
    assert tracker.state_unreadable() is False
    assert tracker.reserve_gateway(5.0)[0] is not None
