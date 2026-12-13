"""create_showing_event: the calendar write and its Firestore record.

This is the most expensive write in the pipeline - it puts a 30-minute
appointment on Alex's calendar, invites the agent who will drive to the house,
and records who is expected there. Every test that books a showing
monkeypatches it away, so the payload it actually sends and the document it
actually writes were never checked. Things that would cost a real showing:

  * `start_datetime` must be the NAIVE Phoenix wall-clock string paired with
    the `timezone` field. Send an offset-aware or UTC string and the renter is
    told 2:00 PM while the calendar says 9:00 PM.
  * attendees must be Alex + the assigned agent + Brianna as VIEWER ONLY
    (rules.BRIANNA_VIEWER: "viewer only, NEVER the agent").
  * the description it writes is read back later by parse_inquirers and
    agent_name_from_event when a renter folds in or cancels. A format drift
    between writer and reader is how a shared event got deleted on 2026-08-21.
  * the ledger write is part of the booking, not bookkeeping: "a showing whose
    renters can't be recorded must not confirm". It must raise so the book
    path lands in mark_failed and the renter is never told "You're all set"
    about a showing nobody recorded.

The real ledger runs against a Firestore stand-in (see fake_firestore), so the
showings document asserted here is the one production code wrote.
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import pytest  # noqa: E402

import calendar_logic as cal  # noqa: E402
import fake_firestore  # noqa: E402
import ledger  # noqa: E402
import responder  # noqa: E402
import rules  # noqa: E402

AZ = rules.AZ_TZ
ADDR = "1641 E Coronado Rd, Phoenix, AZ 85006"
MON_2PM = datetime(2026, 12, 7, 14, 0, tzinfo=AZ)

# Held before any fixture can patch the module attribute, so the end-to-end
# tests below can put the REAL calendar write back into the booking path.
_REAL_CREATE = cal.create_showing_event

# What Composio really returns for GOOGLECALENDAR_CREATE_EVENT.
def _created(event_id="c9k3l1m5n7o9p1q3"):
    return {"successful": True,
            "data": {"response_data": {"id": event_id, "status": "confirmed"}}}


class _Composio:
    def __init__(self, monkeypatch, response=None):
        self.calls = []
        self._response = response if response is not None else _created()
        monkeypatch.setattr(cal, "composio_execute", self._exec)

    def _exec(self, slug, params):
        self.calls.append((slug, params))
        return self._response

    @property
    def payload(self):
        slug, params = self.calls[-1]
        assert slug == "GOOGLECALENDAR_CREATE_EVENT"
        return params


# ---------------------------------------------------------------- payload

def test_the_event_payload_is_what_google_needs(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    api = _Composio(monkeypatch)

    event_id = cal.create_showing_event(ADDR, "Jessica", MON_2PM, rules.ALEX)

    assert event_id == "c9k3l1m5n7o9p1q3"
    p = api.payload
    assert p["calendar_id"] == "primary"
    assert p["summary"] == "Showing — 1641 E Coronado Rd with Jessica"
    assert p["location"] == ADDR
    assert p["event_duration_minutes"] == 30 == rules.SHOWING_MINUTES
    assert p["send_updates"] == "all"


def test_the_start_time_is_naive_phoenix_wall_clock(monkeypatch):
    """Paired with the timezone field. An offset or a UTC conversion here
    moves the showing seven hours off what the renter was told."""
    fake_firestore.install(monkeypatch, ledger)
    api = _Composio(monkeypatch)

    cal.create_showing_event(ADDR, "Jessica", MON_2PM, rules.ALEX)

    p = api.payload
    assert p["start_datetime"] == "2026-12-07T14:00:00"
    assert "+" not in p["start_datetime"] and "Z" not in p["start_datetime"]
    assert p["timezone"] == "America/Phoenix"


def test_an_evening_slot_is_not_rolled_into_the_next_day(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    api = _Composio(monkeypatch)

    cal.create_showing_event(ADDR, "Marcus",
                             datetime(2026, 12, 11, 18, 0, tzinfo=AZ),
                             rules.ALEX)

    assert api.payload["start_datetime"] == "2026-12-11T18:00:00"


def test_only_the_street_goes_in_the_title(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    api = _Composio(monkeypatch)

    cal.create_showing_event("220 N 22nd Pl #2094, Mesa, AZ, 85213", "TJ",
                             MON_2PM, rules.ALEX)

    assert api.payload["summary"] == "Showing — 220 N 22nd Pl #2094 with TJ"
    assert "Mesa" not in api.payload["summary"]


# ---------------------------------------------------------------- attendees

def test_alex_showing_invites_alex_and_brianna_as_viewer(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    api = _Composio(monkeypatch)

    cal.create_showing_event(ADDR, "Jessica", MON_2PM, rules.ALEX)

    p = api.payload
    assert p["attendees"] == ["alex@azfoleyhomes.com", "azfoleyhomes@gmail.com"]
    assert p["attendees"] == sorted(p["attendees"])     # deduped, no repeat
    # Brianna is on the invite but is never named as the agent.
    assert rules.BRIANNA_VIEWER not in p["description"]
    assert "Agent: Alex Foley (alex@azfoleyhomes.com)." in p["description"]


def test_a_cover_agent_is_invited_alongside_alex(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    api = _Composio(monkeypatch)

    cal.create_showing_event(ADDR, "Emilsa", MON_2PM, rules.JACE)

    p = api.payload
    assert p["attendees"] == ["alex@azfoleyhomes.com",
                              "azfoleyhomes@gmail.com",
                              "jacejohnson.re@gmail.com"]
    assert "Agent: Jace Johnson (jacejohnson.re@gmail.com)." in p["description"]


# ------------------------------------------- the description is read back

def test_the_description_parses_back_the_way_fold_and_cancel_read_it(monkeypatch):
    """create writes it; parse_inquirers and agent_name_from_event read it when
    a second renter folds in or one cancels. Writer and reader must agree."""
    db = fake_firestore.install(monkeypatch, ledger)
    api = _Composio(monkeypatch)

    event_id = cal.create_showing_event(ADDR, "Jessica", MON_2PM, rules.RHETT)
    desc = api.payload["description"]

    assert desc == ("Zillow inquiry.\nInquirers: Jessica.\n"
                    "Agent: Rhett Lueck (rhettlueck@gmail.com).")
    assert cal.parse_inquirers(desc) == ["Jessica"]
    # agent_name_from_event prefers the ledger doc create_showing_event wrote.
    event = {"id": event_id, "description": desc}
    assert cal.agent_name_from_event(event) == "Rhett Lueck"
    db.collections["zillow_showings"].clear()           # legacy event path
    assert cal.agent_name_from_event(event) == "Rhett Lueck"


# ---------------------------------------------------------------- ledger doc

def test_the_showing_is_recorded_in_firestore(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    _Composio(monkeypatch)

    event_id = cal.create_showing_event(ADDR, "Jessica", MON_2PM, rules.JACE)

    doc = db.doc("zillow_showings", event_id)
    assert doc["address"] == ADDR
    assert doc["start_iso"] == "2026-12-07T14:00:00-07:00"
    assert doc["agent_name"] == "Jace Johnson"
    assert doc["renters"] == ["Jessica"]
    # The ledger, not the description, is the authority on who is expected.
    assert ledger.get_showing(event_id)["renters"] == ["Jessica"]


def test_the_recorded_start_round_trips_to_the_same_instant(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    _Composio(monkeypatch)

    event_id = cal.create_showing_event(ADDR, "Jessica", MON_2PM, rules.ALEX)

    stored = datetime.fromisoformat(db.doc("zillow_showings", event_id)["start_iso"])
    assert stored == MON_2PM
    assert stored.astimezone(AZ).strftime("%-I:%M %p") == "2:00 PM"


# ---------------------------------------------------------------- failures

@pytest.mark.parametrize("response", [
    {"successful": True, "data": {"response_data": {"status": "confirmed"}}},
    {"successful": False, "error": "Invalid attendee"},
    {"successful": True, "data": {}},
    {},
])
def test_a_response_with_no_event_id_raises_and_records_nothing(monkeypatch,
                                                                response):
    """No id means we cannot prove the showing exists. Raising is what keeps
    the confirmation email from going out, and no phantom showing may be
    left behind in Firestore for the cancel path to find."""
    db = fake_firestore.install(monkeypatch, ledger)
    _Composio(monkeypatch, response)

    with pytest.raises(RuntimeError, match="create_event returned no id"):
        cal.create_showing_event(ADDR, "Jessica", MON_2PM, rules.ALEX)

    assert db.ids("zillow_showings") == []


def test_alternate_success_shapes_still_yield_the_id(monkeypatch):
    for response in (
            {"data": {"response_data": {"id": "evA"}}},
            {"data": {"event": {"id": "evA"}}},
            {"data": {"id": "evA"}},
            {"id": "evA"}):
        fake_firestore.install(monkeypatch, ledger)
        _Composio(monkeypatch, response)
        assert cal.create_showing_event(ADDR, "Jessica", MON_2PM,
                                        rules.ALEX) == "evA"


def test_a_ledger_write_failure_propagates(monkeypatch):
    """The tripwire: the booking is event + record, and a record we could not
    write must fail the booking rather than confirm an unrecorded showing."""
    _Composio(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("503 DEADLINE_EXCEEDED on zillow_showings")

    monkeypatch.setattr(cal.ledger, "upsert_showing", boom)

    with pytest.raises(RuntimeError, match="zillow_showings"):
        cal.create_showing_event(ADDR, "Jessica", MON_2PM, rules.ALEX)


# ------------------------------------------- the tripwire, end to end

def test_an_unrecordable_showing_never_confirms_to_the_renter(monkeypatch):
    """Drive the real booking path with the real create_showing_event and a
    Firestore that rejects the showings write: the renter must NOT be told
    "You're all set" about a showing nothing recorded."""
    from test_book_renter_windows import _cand, _cls, _wire

    now = datetime(2026, 12, 6, 9, 0, tzinfo=AZ)        # Sunday
    cls = _cls("propose_time", [_cand("2026-12-07", "14:00",
                                      raw="Monday at 2pm")])
    calls = _wire(monkeypatch, now, {"Monday at 2": cls})
    # Put the REAL calendar write back, with its Firestore record broken.
    monkeypatch.setattr(responder.cal, "create_showing_event",
                        _REAL_CREATE)
    api = _Composio(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("503 DEADLINE_EXCEEDED on zillow_showings")

    monkeypatch.setattr(cal.ledger, "upsert_showing", boom)

    out = responder.handle_new_inquiry("t-x", "Jessica", ADDR,
                                       "relay@convo.zillow.com",
                                       "Could I see it Monday at 2pm?", "m-x")

    assert out == "skipped:event-failed"
    assert calls["replies"] == []                 # nothing claimed a booking
    assert calls["transitions"] == []             # thread never went BOOKED
    assert api.calls                              # the create was attempted


def test_a_recordable_showing_does_confirm(monkeypatch):
    """The same path with Firestore healthy: event created, then the email."""
    from test_book_renter_windows import _cand, _cls, _wire

    now = datetime(2026, 12, 6, 9, 0, tzinfo=AZ)
    cls = _cls("propose_time", [_cand("2026-12-07", "14:00",
                                      raw="Monday at 2pm")])
    calls = _wire(monkeypatch, now, {"Monday at 2": cls})
    monkeypatch.setattr(responder.cal, "create_showing_event",
                        _REAL_CREATE)
    db = fake_firestore.install(monkeypatch, ledger)
    monkeypatch.setattr(cal.ledger, "upsert_showing", ledger.upsert_showing)
    _Composio(monkeypatch)

    out = responder.handle_new_inquiry("t-y", "Jessica", ADDR,
                                       "relay@convo.zillow.com",
                                       "Could I see it Monday at 2pm?", "m-y")

    assert out == "sent"
    body = calls["replies"][0]
    assert "You're all set" in body
    assert "Monday, December 7, at 2:00 PM" in body
    assert db.doc("zillow_showings", "c9k3l1m5n7o9p1q3")["renters"] == ["Jessica"]
