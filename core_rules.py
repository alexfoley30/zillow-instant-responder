"""The subset of rules.py that scripts/shadow_dump.py also needs.

WHY THIS FILE EXISTS: shadow_dump.py must run on Apple's /usr/bin/python3
(3.9.6) - the only interpreter on Alex's Mac with firebase_admin installed -
so it cannot import rules.py, which uses PEP 604 `X | None` annotations that
raise TypeError at import on 3.9. It used to hand-copy ~30 lines of rules.py
instead, and the copies drifted (the copy still used substring street-number
matching, which rules.py fixed after it blocked the wrong house, and it was
missing the midnight-crossing window guard).

So: KEEP THIS FILE 3.9-COMPATIBLE. No `X | None` annotations, no match
statements, no walrus in a comprehension target. rules.py re-exports
everything here, so the rest of the pipeline keeps calling `rules.in_window`,
`rules.same_property` etc. and nothing else needs to know this file exists.
Zero I/O, zero local imports.
"""

import re
from datetime import timedelta, time

# Showing windows (America/Phoenix). weekday(): Mon=0 .. Sun=6
SHOWING_WINDOWS = {
    0: (time(10, 0), time(18, 30)),  # Mon
    1: (time(10, 0), time(15, 0)),   # Tue
    2: (time(10, 0), time(18, 30)),  # Wed
    3: (time(10, 0), time(15, 0)),   # Thu
    4: (time(10, 0), time(18, 30)),  # Fri
    5: (time(10, 0), time(14, 0)),   # Sat
    6: (time(10, 0), time(14, 0)),   # Sun
}

MIN_NOTICE_HOURS = 2          # same-day allowed since 2026-07-27
SHOWING_MINUTES = 30

DIRECTIONALS = {"n", "s", "e", "w", "ne", "nw", "se", "sw",
                 "north", "south", "east", "west"}
STREET_TYPES = {"ave", "avenue", "st", "street", "dr", "drive", "rd", "road",
                 "ln", "lane", "ct", "court", "blvd", "boulevard", "way",
                 "pl", "place", "cir", "circle", "trl", "trail", "pkwy",
                 "parkway", "loop", "ter", "terrace"}


# ---------------------------------------------------------------- address

def street_head(address):
    """Everything before the first comma: '1641 E Coronado Rd, Phoenix, AZ
    85006' -> '1641 E Coronado Rd'. The city/state/zip tail is never part of
    identifying WHICH house a message is about."""
    return (address or "").split(",")[0]


def number_and_core(address):
    """'3309 E San Remo Ave' -> ('3309', 'san remo'); (None, None) if
    unparseable. Directionals and street types are dropped so 'E San Remo Ave'
    and 'San Remo' collapse to the same core."""
    tokens = re.findall(r"[a-z0-9']+", (address or "").lower())
    if not tokens or not tokens[0].isdigit():
        return None, None
    core = [t for t in tokens[1:]
            if t not in DIRECTIONALS and t not in STREET_TYPES]
    return tokens[0], " ".join(core)


def number_present(number, haystack):
    """Whole-token street-number match: '1641' must not match inside '16413'
    (regression test caught the substring version blocking the wrong house)."""
    return re.search(r"\b%s\b" % re.escape(number), haystack) is not None


def same_property(address, haystack):
    """Same-property-only rule: BOTH street number and street-name core present."""
    number, core = number_and_core(street_head(address))
    if not number or not core:
        return False
    hay = (haystack or "").lower()
    return number_present(number, hay) and core in hay


def is_blocked_address(address, blocked_list):
    """True when `address` is one of the leased homes in `blocked_list`."""
    a = (address or "").lower()
    for blocked in blocked_list or []:
        number, core = number_and_core(blocked)
        if number and core and number_present(number, a) and core in a:
            return True
    return False


# ---------------------------------------------------------------- windows

def in_window(start_az):
    """True when a SHOWING_MINUTES slot starting at start_az fits entirely
    inside that weekday's showing window."""
    lo, hi = SHOWING_WINDOWS[start_az.weekday()]
    end_dt = start_az + timedelta(minutes=SHOWING_MINUTES)
    # A slot that crosses midnight wrapped .time() to 00:00 and passed the
    # close check - 11:30 PM counted as "in window" (round-2 shadow, Lyndsey).
    if end_dt.date() != start_az.date():
        return False
    # start inside window and the 30-min slot must end by window close
    return lo <= start_az.time() and end_dt.time() <= hi
