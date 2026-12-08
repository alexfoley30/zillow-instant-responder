"""The blocked (leased / off market) list that scripts/sync_facts.py pushes to
Firestore. Loaded from the real file; nothing here talks to Firestore."""
import importlib.util
import os

import rules

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _blocked():
    spec = importlib.util.spec_from_file_location(
        "sync_facts", os.path.join(ROOT, "scripts", "sync_facts.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)          # defines the list; main() is not run
    return mod.BLOCKED_ADDRESSES


def test_queen_creek_102_is_blocked():
    # Lease signed 2026-12-01, move-in 12/19 (Alex 2026-12-07).
    blocked = _blocked()
    assert rules.is_blocked_address(
        "250 W Queen Creek Rd #102, Chandler, AZ, 85248", blocked)
    assert rules.is_blocked_address(
        "250 W Queen Creek Rd #102, Chandler, AZ 85248", blocked)


def test_a_listed_home_is_not_blocked():
    assert not rules.is_blocked_address(
        "999 W Example Rd, Chandler, AZ, 85248", _blocked())
