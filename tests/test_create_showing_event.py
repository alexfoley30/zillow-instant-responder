"""calendar_logic.create_showing_event — the function that actually books the
showing on the calendar and records who is on it.

Every test in this suite that reaches a booking stubs it out, so the real
payload, the no-id tripwire and the showings-ledger write have never been
asserted. What it costs when this is wrong: a renter gets a confirmation email
naming a time that is on nobody's calendar, or the agent who is supposed to
open the door is not invited to the event.
"""
from datetime import datetime

import pytest

import calendar_logic as cal
import fake_firestore
import ledger
import rules

ADDRESS = "2118 S El Marino, Mesa, AZ, 85202"
EVENT_ID = "7c9k4b1v8m2qf6e3r5t0y8u1ab"
START = datetime(2026, 12, 16, 15, 15, tzinfo=rules.AZ_TZ)


class _Composio:
    """Records what was sent and replies with a Composio-shaped response."""

    def __init__(self, monkeypatch, response):
        self.calls = []
        self._response = response
        monkeypatch.setattr(cal, "composio_execute", self._execute)

    def _execute(self, slug, payload):
        self.calls.append((slug, payload))
        return self._response

    @property
    def payload(self):
        return next(p for s, p in self.calls
                    if s == "GOOGLECALENDAR_CREATE_EVENT")


def _created(event_id=EVENT_ID):
    return {"successful": True, "data": {"response_data": {"id": event_id}}}


# ---------------------------------------------------------------- the payload

def test_the_event_it_books_carries_the_house_the_renter_and_the_agent(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    stub = _Composio(monkeypatch, _created())

    assert cal.create_showing_event(ADDRESS, "Jessica", START, rules.JACE) == EVENT_ID

    p = stub.payload
    assert p["calendar_id"] == "primary"
    assert p["summary"] == "Showing — 2118 S El Marino with Jessica"
    assert p["location"] == ADDRESS
    assert p["description"] == ("Zillow inquiry.\nInquirers: Jessica.\n"
                                "Agent: Jace Johnson (jacejohnson.re@gmail.com).")
    assert p["start_datetime"] == "2026-12-16T15:15:00"
    assert p["event_duration_minutes"] == 30
    assert p["timezone"] == "America/Phoenix"
    assert p["send_updates"] == "all"


def test_alex_the_showing_agent_and_the_viewer_are_all_invited(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    stub = _Composio(monkeypatch, _created())
    cal.create_showing_event(ADDRESS, "Jessica", START, rules.RHETT)
    assert stub.payload["attendees"] == ["alex@azfoleyhomes.com",
                                         "azfoleyhomes@gmail.com",
                                         "rhettlueck@gmail.com"]


def test_a_showing_alex_runs_himself_invites_him_once(monkeypatch):
    # Alex is both the owner and the agent; a duplicated invitee is a
    # rejected create, not a second invitation.
    fake_firestore.install(monkeypatch, ledger)
    stub = _Composio(monkeypatch, _created())
    cal.create_showing_event(ADDRESS, "Jessica", START, rules.ALEX)
    assert stub.payload["attendees"] == ["alex@azfoleyhomes.com",
                                         "azfoleyhomes@gmail.com"]


def test_the_description_is_the_format_parse_inquirers_reads_back(monkeypatch):
    # The create format and the parser have drifted apart before (audit 8/25).
    fake_firestore.install(monkeypatch, ledger)
    stub = _Composio(monkeypatch, _created())
    cal.create_showing_event(ADDRESS, "Sezer", START, rules.ALEX)
    desc = stub.payload["description"]
    assert cal.parse_inquirers(desc) == ["Sezer"]
    assert cal.agent_name_from_event({"description": desc}) == "Alex Foley"


# ------------------------------------------------- what the booking records

def test_the_showing_is_recorded_so_folds_and_cancels_have_an_authority(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    _Composio(monkeypatch, _created())

    cal.create_showing_event(ADDRESS, "Jessica", START, rules.JACE)

    doc = db.docs[f"zillow_showings/{EVENT_ID}"]
    assert doc["address"] == ADDRESS
    assert doc["start_iso"] == "2026-12-16T15:15:00-07:00"
    assert doc["agent_name"] == "Jace Johnson"
    assert doc["renters"] == ["Jessica"]


def test_the_recorded_agent_is_the_one_the_confirmation_will_name(monkeypatch):
    # Fold confirmations used to hardcode Alex while the event said Rhett.
    fake_firestore.install(monkeypatch, ledger)
    _Composio(monkeypatch, _created())
    cal.create_showing_event(ADDRESS, "Jessica", START, rules.RHETT)
    assert cal.agent_name_from_event({"id": EVENT_ID}) == "Rhett Lueck"


# ---------------------------------------------------------------- tripwires

@pytest.mark.parametrize("response", [
    {"successful": True, "data": {"response_data": {"id": EVENT_ID}}},
    {"successful": True, "data": {"event": {"id": EVENT_ID}}},
    {"successful": True, "data": {"id": EVENT_ID}},
    {"id": EVENT_ID},
])
def test_the_event_id_is_found_in_every_shape_composio_returns(monkeypatch, response):
    fake_firestore.install(monkeypatch, ledger)
    _Composio(monkeypatch, response)
    assert cal.create_showing_event(ADDRESS, "Jessica", START, rules.ALEX) == EVENT_ID


@pytest.mark.parametrize("response", [
    {"successful": False, "error": "400 Bad Request"},
    {"successful": True, "data": {"response_data": {}}},
    {"successful": True, "data": {}},
])
def test_a_create_that_returned_no_event_id_fails_loud(monkeypatch, response):
    """A silent 400 here is how a renter gets confirmed into a showing that
    does not exist (2026-08-25, Alec: email sent, calendar write rejected)."""
    db = fake_firestore.install(monkeypatch, ledger)
    _Composio(monkeypatch, response)

    with pytest.raises(RuntimeError):
        cal.create_showing_event(ADDRESS, "Jessica", START, rules.ALEX)

    # And nothing is recorded as booked.
    assert db.docs == {}


def test_a_showing_whose_renters_cannot_be_recorded_does_not_confirm(monkeypatch):
    """The ledger write is part of the booking, not bookkeeping: if it fails
    the caller must land in mark_failed like any other create failure, never
    return an id the confirmation path will email on."""
    _Composio(monkeypatch, _created())
    monkeypatch.setattr(ledger, "init_db",
                        lambda: (_ for _ in ()).throw(
                            RuntimeError("503 failed to connect")))
    with pytest.raises(RuntimeError):
        cal.create_showing_event(ADDRESS, "Jessica", START, rules.ALEX)
