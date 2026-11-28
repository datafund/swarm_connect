"""A pool allowance record that parses but has no usable day or used is unreadable.

Only a missing file means a fresh day. A record without `day` (or with a day
that is not a date string), or today's record without `used`, handed out a
fresh allowance and the next acquire saved over the record. It is now refused
and kept like any other unreadable allowance record.
"""
import json

import pytest

from app.core.config import settings
from app.services import pool_allowance
from app.services.pool_allowance import PoolAllowanceTracker


@pytest.mark.parametrize("record", [
    {"used": {"(unlisted)|small": 5}},                   # no day
    {"day": None, "used": {"(unlisted)|small": 5}},      # day is not a date string
    {"day": "TODAY", "usd": {"(unlisted)|small": 5}},    # today, no used
], ids=["no_day", "null_day", "no_used"])
def test_record_without_day_or_used_is_refused_and_kept(tmp_path, monkeypatch, record):
    monkeypatch.setattr(settings, "POOL_DEFAULT_DAILY_ALLOWANCE", 5)
    body = json.dumps(record).replace("TODAY", pool_allowance._today())
    path = tmp_path / "allowance.json"
    path.write_text(body)
    tracker = PoolAllowanceTracker(state_file=str(path))
    assert tracker.state_unreadable() is True
    allowed, info = tracker.check(None, "small")
    assert not allowed and info["state_unreadable"]
    tracker.consume(None, "small")
    assert path.read_text() == body
    backups = list(tmp_path.glob("allowance.json.corrupt-*"))
    assert len(backups) == 1 and backups[0].read_text() == body


def test_a_previous_days_record_without_used_is_still_a_fresh_day(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "POOL_DEFAULT_DAILY_ALLOWANCE", 5)
    path = tmp_path / "allowance.json"
    path.write_text(json.dumps({"day": "1999-01-01"}))
    tracker = PoolAllowanceTracker(state_file=str(path))
    assert tracker.state_unreadable() is False
    assert tracker.check(None, "small")[0] is True
