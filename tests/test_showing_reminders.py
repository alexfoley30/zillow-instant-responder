"""Showing-reminder window and copy (added 2026-08-29, one reminder since 2026-11-28).

One confirm-your-tour email, about three hours out. These tests call the
production decision function and the production template - no inline
re-implementations, because a hand-copied test is exactly how the 8/22
consolidated-cancel "fix" shipped dead (memory: tests-call-real-functions).
"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cron  # noqa: E402
import templates as T  # noqa: E402
from rules import AZ_TZ  # noqa: E402


def az(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=AZ_TZ)


# ---------------------------------------------------------------- window

def test_three_hours_out_is_due():
    start = az(2026, 9, 1, 12)
    assert cron.reminder_due(start, az(2026, 9, 1, 9)) == "soon"
    assert cron.reminder_due(start, az(2026, 9, 1, 11, 30)) == "soon"


def test_more_than_three_hours_out_is_not_due():
    start = az(2026, 9, 1, 12)
    assert cron.reminder_due(start, az(2026, 9, 1, 8, 59)) is None


def test_nothing_goes_out_the_day_before():
    """11/28: booked at 1:24pm for noon the next day, reminded at 4:11pm."""
    start = az(2026, 11, 29, 12)
    booked = az(2026, 11, 28, 13, 24)
    for hour in (16, 18, 21, 23):
        assert cron.reminder_due(start, az(2026, 11, 28, hour, 11), booked) is None
    assert cron.reminder_due(start, az(2026, 11, 29, 9), booked) == "soon"


def test_past_showing_is_never_due():
    start = az(2026, 9, 1, 10)
    assert cron.reminder_due(start, az(2026, 9, 1, 10, 1)) is None
    assert cron.reminder_due(start, az(2026, 9, 2, 9)) is None


def test_fresh_booking_skips_the_note():
    """Booked 10 minutes ago for a tour 2h out: the confirmation is still on
    their screen, a reminder on top of it is noise."""
    start = az(2026, 9, 1, 10)
    now = az(2026, 9, 1, 8, 30)
    assert cron.reminder_due(start, now, booked_at_az=now - timedelta(minutes=10)) is None


def test_old_booking_still_gets_the_note():
    start = az(2026, 9, 1, 10)
    now = az(2026, 9, 1, 8, 30)
    assert cron.reminder_due(start, now,
                             booked_at_az=now - timedelta(hours=30)) == "soon"


def test_missing_inputs_are_safe():
    assert cron.reminder_due(None, az(2026, 9, 1, 8)) is None
    assert cron.reminder_due(az(2026, 9, 1, 10), None) is None


# ------------------------------------------------------------------ copy

def _soon(agent="Rhett Lueck"):
    return T.showing_reminder_soon("Owen", "2118 S El Marino",
                                   "today at 10:00 AM", agent)


def test_reminder_asks_rather_than_announces():
    """Alex's ask was to CONFIRM the showing still works, so it has to contain
    a question, or it is just an FYI."""
    assert "?" in _soon()


def test_reminder_carries_time_address_and_agent():
    body = _soon()
    assert "Owen" in body
    assert "2118 S El Marino" in body
    assert "10:00 AM" in body
    assert "Rhett Lueck will meet you there" in body
    assert T.SIGNATURE in body


def test_alex_meets_them_himself():
    body = _soon("Alex Foley")
    assert "I'll meet you there" in body
    assert "Alex Foley will meet you there" not in body


def test_reminder_is_not_the_booking_confirmation():
    """The pre-send review gate blocks near-verbatim repeats. The reminder
    must not read as the confirmation, or every one of them gets blocked."""
    confirm = T.booking_confirmation("Owen", "2118 S El Marino",
                                     "tomorrow at 10:00 AM", "Rhett Lueck")
    assert "You're all set" not in _soon()
    assert confirm != _soon()


def test_no_em_dashes_in_reminder_body():
    """House rule: the signature's em dash is the only sanctioned one."""
    assert "\u2014" not in _soon().replace(T.SIGNATURE, "")
