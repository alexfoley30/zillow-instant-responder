"""scripts/shadow_dump.py hand-copies ~30 lines of rules.py because it has to
run on Apple's Python 3.9, which cannot import rules.py at all (PEP 604
annotations). A copy nobody checks is a copy that drifts, and this one had:

  * addr_matches used a substring street-number test, so '1641 E Coronado Rd'
    matched '16413 E Coronado Rd' - the exact bug rules._number_present was
    written to fix, re-introduced in the tool that audits DRY_RUN before
    anyone flips it live. The audit would call a neighbouring address a
    leased-house exposure.
  * in_window was missing the midnight guard, so an 11:30 PM slot read as
    in-window and the audit cleared bookings rules.in_window rejects.

This test is the sync check the docstring there promises: the mirror must
AGREE with rules.py, function by function, on the cases that matter.
"""
import importlib.util
import os
import sys
import warnings
from datetime import datetime, timedelta

import rules

_SD_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "scripts", "shadow_dump.py")


def _load_shadow_dump():
    """Import the script by path. It is not a package module, and it sets
    global warning filters + env vars on import, so both are restored here to
    keep the rest of the suite unaffected."""
    env_before = {k: os.environ.get(k)
                  for k in ("GRPC_VERBOSITY", "GLOG_minloglevel")}
    try:
        with warnings.catch_warnings():
            spec = importlib.util.spec_from_file_location("_shadow_dump", _SD_PATH)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
    finally:
        for k, v in env_before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return mod


sd = _load_shadow_dump()


def test_mirrored_constants_match_rules():
    assert sd.SHOWING_WINDOWS == rules.SHOWING_WINDOWS
    assert sd.MIN_NOTICE_HOURS == rules.MIN_NOTICE_HOURS
    assert sd.SHOWING_MINUTES == rules.SHOWING_MINUTES
    assert sd._DIRECTIONALS == rules._DIRECTIONALS
    assert sd._STREET_TYPES == rules._STREET_TYPES
    assert sd.KNOWN_AGENTS == {a["name"] for a in rules.AGENTS.values()}


ADDRESSES = [
    "3309 E San Remo Ave",
    "3309 E San Remo Ave, Gilbert, AZ 85234",
    "1641 E Coronado Rd, Phoenix, AZ 85006",
    # The drift case: same street, house number one digit longer.
    "16413 E Coronado Rd, Phoenix, AZ 85006",
    "164 E Coronado Rd, Phoenix, AZ 85006",
    "1294 E Apricot Ln, Gilbert, AZ 85298",
    "220 N 22nd Pl #2094, Mesa, AZ 85213",
    "30209 N Yucca Dr",
    "",
    "no number here",
]


def test_number_and_core_matches_rules():
    for addr in ADDRESSES:
        assert sd.number_and_core(addr) == rules.number_and_core(addr), addr


def test_addr_matches_agrees_with_is_blocked_address():
    blocked_list = ["3309 E San Remo Ave", "1641 E Coronado Rd",
                    "1294 E Apricot Ln", "220 N 22nd Pl", "no number here"]
    for blocked in blocked_list:
        for addr in ADDRESSES:
            assert sd.addr_matches(blocked, addr) is bool(
                rules.is_blocked_address(addr, [blocked])), (blocked, addr)


def test_street_number_is_not_matched_as_a_substring():
    """The regression that drifted back in: a longer house number on the same
    street is a DIFFERENT house and must not read as blocked."""
    assert sd.addr_matches("1641 E Coronado Rd",
                           "1641 E Coronado Rd, Phoenix, AZ 85006") is True
    assert sd.addr_matches("1641 E Coronado Rd",
                           "16413 E Coronado Rd, Phoenix, AZ 85006") is False


def _slots():
    """Every :00/:30 start across a full week, plus the late-night edges."""
    base = datetime(2026, 12, 7, 0, 0, tzinfo=rules.AZ_TZ)  # a Monday
    return [base + timedelta(minutes=30 * i) for i in range(7 * 48)]


def test_in_window_agrees_with_rules_for_every_slot_of_the_week():
    for dt in _slots():
        assert sd.in_window(dt) == rules.in_window(dt), dt.isoformat()


def test_slot_crossing_midnight_is_out_of_window():
    """11:30 PM + 30 min wraps to 00:00, which compared as <= the window
    close. Mon-Fri close at 6:30 PM, so this must be out either way."""
    late = datetime(2026, 12, 7, 23, 30, tzinfo=rules.AZ_TZ)
    assert sd.in_window(late) is False
    assert rules.in_window(late) is False


def test_blocked_list_mirror_is_in_sync_with_sync_facts():
    """shadow_dump's EXPECTED_BLOCKED says "Must match sync_facts.py
    BLOCKED_ADDRESSES" - it is a subset of it, so every entry must still be
    on the real list or the audit checks an address nobody blocks."""
    sys.path.insert(0, os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
    try:
        import sync_facts
    finally:
        sys.path.pop(0)
    live = {a.lower() for a in sync_facts.BLOCKED_ADDRESSES}
    for addr, _note in sd.EXPECTED_BLOCKED:
        assert addr.lower() in live, addr
