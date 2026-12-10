"""responder._iso_dt: one reader for the ISO timestamps on a thread doc.

Six scheduling decisions each carried their own try/except around
datetime.fromisoformat (maint, 2026-12-10). A stored string that will not
parse, or one stored without an offset, must never raise out of the decision
it feeds - _offer_is_live was the only one of the six that caught the second
case, so the helper settles it for all of them.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import ledger
import responder

AZ = ZoneInfo("America/Phoenix")


def test_reads_a_stored_aware_timestamp():
    assert responder._iso_dt("2026-12-10T14:30:00-07:00") == \
        datetime(2026, 12, 10, 14, 30, tzinfo=AZ)


def test_none_for_missing_empty_and_malformed():
    assert responder._iso_dt(None) is None
    assert responder._iso_dt("") is None
    assert responder._iso_dt("not a date") is None
    assert responder._iso_dt(12345) is None


def test_a_naive_timestamp_is_read_as_arizona():
    got = responder._iso_dt("2026-12-10T14:30")
    assert got == datetime(2026, 12, 10, 14, 30, tzinfo=AZ)


def test_offer_is_live_survives_a_naive_offered_start():
    """The comparison against now_az used to sit inside the try/except."""
    now = datetime(2026, 12, 10, 9, 0, tzinfo=AZ)
    doc = {"offered_start_iso": "2026-12-10T14:30",
           "state": ledger.AWAITING_TIME}
    assert responder._offer_is_live(doc, now) is True


def test_offer_is_live_ignores_an_unparseable_offered_start():
    now = datetime(2026, 12, 10, 9, 0, tzinfo=AZ)
    doc = {"offered_start_iso": "garbage", "state": ledger.AWAITING_TIME}
    assert responder._offer_is_live(doc, now) is False


def test_confirms_booking_is_false_on_a_bad_booked_start():
    doc = {"state": ledger.BOOKED, "booked_start_iso": ""}
    now = datetime(2026, 12, 10, 9, 0, tzinfo=AZ)
    assert responder._confirms_booking(doc, {}, "yes", now, [], "m1") is False


def test_future_proposals_drops_past_and_unparseable_slots():
    now = datetime(2026, 12, 10, 9, 0, tzinfo=AZ)
    doc = {"proposed_slots_iso": ["2026-12-10T08:00:00-07:00", "junk",
                                  "2026-12-10T11:00:00-07:00"]}
    assert responder._future_proposals(doc, now) == [
        datetime(2026, 12, 10, 11, 0, tzinfo=AZ)]


def test_pick_proposed_slot_shares_that_same_list():
    """_pick_proposed_slot re-derived the future-proposal list inline; a bare
    yes still takes the first future proposal, not the stale one."""
    now = datetime(2026, 12, 10, 9, 0, tzinfo=AZ)
    doc = {"proposed_slots_iso": ["2026-12-10T08:00:00-07:00",
                                  "2026-12-10T11:00:00-07:00",
                                  "2026-12-10T13:00:00-07:00"]}
    assert responder._pick_proposed_slot(doc, {}, "yes please", now) == \
        datetime(2026, 12, 10, 11, 0, tzinfo=AZ)


def test_we_offered_matches_a_proposed_slot_and_ignores_junk():
    start = datetime(2026, 12, 10, 11, 0, tzinfo=AZ)
    assert responder._we_offered(
        {"proposed_slots_iso": ["junk", "2026-12-10T11:00:00-07:00"]}, start)
    assert not responder._we_offered({"proposed_slots_iso": ["junk", ""]}, start)
    assert not responder._we_offered({}, start)


def test_offered_start_needs_a_recorded_event():
    doc = {"offered_start_iso": "2026-12-10T11:00:00-07:00"}
    assert responder._offered_start(doc) is None
    assert responder._offered_start(dict(doc, offered_event_id="e1")) == \
        datetime(2026, 12, 10, 11, 0, tzinfo=AZ)
