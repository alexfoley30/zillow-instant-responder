"""core_rules.py is the ONE copy of the address + window rules.

scripts/shadow_dump.py runs on Apple's 3.9 and used to hand-copy ~30 lines of
rules.py. The copies drifted, and both drifts mattered:

  * street-number matching went back to a substring test, so the audit that
    decides whether DRY_RUN is safe to flip reported 16413 E Coronado as the
    leased 1641 E Coronado;
  * in_window lost the midnight-crossing guard, so an 11:30 PM slot read as
    inside Wednesday's window.

These tests fail if either copy comes back.
"""

import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_rules  # noqa: E402
import rules  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHADOW = os.path.join(REPO, "scripts", "shadow_dump.py")

# Everything rules.py re-exports must BE the core_rules object, not a lookalike.
SHARED = ["MIN_NOTICE_HOURS", "SHOWING_MINUTES", "SHOWING_WINDOWS",
          "in_window", "is_blocked_address", "number_and_core",
          "same_property", "street_head"]


def test_rules_reexports_core_rules_itself():
    for name in SHARED:
        assert getattr(rules, name) is getattr(core_rules, name), name


def test_shadow_dump_imports_the_shared_rules():
    src = open(SHADOW).read()
    assert "from core_rules import" in src
    for name in ("number_and_core", "in_window", "addr_matches",
                 "SHOWING_WINDOWS", "_STREET_TYPES", "_DIRECTIONALS"):
        assert not re.search(rf"^(def {name}\(|{name} = )", src, re.M), \
            f"shadow_dump re-copied {name} instead of importing core_rules"


def test_street_number_match_is_whole_token():
    """The drift that mattered: 1641 must not match inside 16413."""
    blocked = ["1641 E Coronado Rd"]
    assert core_rules.is_blocked_address("1641 E Coronado Rd, Phoenix, AZ", blocked)
    assert not core_rules.is_blocked_address("16413 E Coronado Rd, Phoenix, AZ", blocked)
    assert core_rules.same_property("1641 E Coronado Rd", "showing 1641 e coronado rd")
    assert not core_rules.same_property("1641 E Coronado Rd",
                                       "showing 16413 e coronado rd")


def test_slot_crossing_midnight_is_out_of_window():
    """The other drift: 11:30 PM wrapped to 00:00 and passed the close check."""
    assert not core_rules.in_window(datetime(2026, 12, 23, 23, 30))  # Wed
    assert core_rules.in_window(datetime(2026, 12, 23, 18, 0))       # Wed, closes 18:30


def test_core_rules_stays_importable_on_python_39():
    """No PEP 604 annotations: shadow_dump imports this file on 3.9.6."""
    src = open(os.path.join(REPO, "core_rules.py")).read()
    assert not re.search(r"->\s*\w+\s*\|", src), "PEP 604 return annotation"
    assert not re.search(r":\s*\w+\s*\|\s*None", src), "PEP 604 param annotation"
