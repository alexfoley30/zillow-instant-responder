"""cron._showing_reminders - the loop that emails every booked renter.

reminder_due (the window) and showing_reminder_soon (the copy) each had tests;
the loop that decides WHO gets mailed had none, and that is where the costly
mistakes live: mailing a renter about a home that has since leased, talking
over Alex on a thread he owns, or naming the wrong agent so the renter waits
for someone who is not coming (the 10/23 stale-Rhett reminder, which read the
thread doc instead of the showings ledger).

These drive the real loop against an in-memory Firestore and capture what the
single send path (responder.send_stage) is handed.
"""
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import calendar_logic as cal  # noqa: E402
import cron  # noqa: E402
import ledger  # noqa: E402
import responder  # noqa: E402
from rules import AZ_TZ  # noqa: E402
from _firestore_double import FakeFirestore  # noqa: E402

THREAD = "19a7c0be55d4f012"
EVENT = "7k2m9p4q8r6s1t3u5v7w9x"
RELAY = "jessica.m.4h7k@convo.zillow.com"
ADDRESS = "4607 E Weldon Ave, Phoenix, AZ 85018"
LEASED = "1641 E Coronado Rd, Phoenix, AZ 85006"

# zillow_config/properties, as scripts/sync_facts.py writes it.
BLOCKLIST = {"blocked_addresses": ["1641 E Coronado Rd", "3309 E San Remo Ave"]}


def booked_thread(**over):
    """A zillow_threads doc in the shape responder's book path transitions to
    (ledger.transition(thread, BOOKED, event_id=..., booked_start_iso=...,
    agent=...))."""
    start_az = datetime.now(AZ_TZ) + timedelta(hours=2)
    doc = {
        "state": ledger.BOOKED,
        "property_address": ADDRESS,
        "renter_name": "Jessica",
        "relay_email": RELAY,
        "event_id": EVENT,
        "booked_start_iso": start_az.isoformat(),
        "agent": "Alex Foley",
        # booked a few hours ago, so the 90-minute just-confirmed guard is clear
        "last_action_at": datetime.now(AZ_TZ) - timedelta(hours=5),
    }
    doc.update(over)
    return doc


def showing(**over):
    """A zillow_showings doc in the shape ledger.upsert_showing writes."""
    doc = {
        "address": ADDRESS,
        "start_iso": (datetime.now(AZ_TZ) + timedelta(hours=2)).isoformat(),
        "agent_name": "Alex Foley",
        "renters": ["Jessica"],
    }
    doc.update(over)
    return doc


@pytest.fixture
def wired(monkeypatch):
    sent = []

    def _send_stage(thread_id, stage_key, relay, body, add, remove, meta,
                    trigger_message_id=""):
        sent.append({"thread_id": thread_id, "stage": stage_key, "relay": relay,
                     "body": body, "meta": meta})
        return "sent"

    monkeypatch.setattr(responder, "send_stage", _send_stage)

    def _build(threads, showings=None, config=BLOCKLIST):
        fake = FakeFirestore({
            "zillow_threads": threads,
            "zillow_showings": showings if showings is not None else {EVENT: showing()},
            # config=None models the collection before sync_facts has ever run
            "zillow_config": {"properties": config} if config is not None else {},
        })
        monkeypatch.setattr(ledger, "init_db", lambda: fake)
        return fake

    _build.sent = sent
    return _build


def _start_az(thread_doc):
    return datetime.fromisoformat(thread_doc["booked_start_iso"]).astimezone(AZ_TZ)


# --------------------------------------------------------------- happy path

def test_a_tour_two_hours_out_gets_one_reminder(wired):
    doc = booked_thread()
    wired({THREAD: doc})

    cron._showing_reminders()

    assert len(wired.sent) == 1
    msg = wired.sent[0]
    assert msg["thread_id"] == THREAD
    assert msg["relay"] == RELAY
    # keyed on the event, so a reschedule's new event earns its own reminder
    assert msg["stage"] == f"reminder_2h__{EVENT}"
    assert msg["meta"]["event_id"] == EVENT
    body = msg["body"]
    assert body.startswith("Hi Jessica,")
    assert "Your tour is coming up today:" in body
    assert ADDRESS in body
    assert _start_az(doc).strftime("%-I:%M %p") in body
    assert "(Arizona time)" in body
    assert "I'll meet you there" in body
    assert "Are you still able to make it?" in body


def test_a_tour_five_hours_out_is_left_alone(wired):
    far = (datetime.now(AZ_TZ) + timedelta(hours=5)).isoformat()
    wired({THREAD: booked_thread(booked_start_iso=far)},
          showings={EVENT: showing(start_iso=far)})

    cron._showing_reminders()

    assert wired.sent == []


def test_a_tour_booked_minutes_ago_is_not_reminded_on_top_of_the_confirmation(wired):
    wired({THREAD: booked_thread(
        last_action_at=datetime.now(AZ_TZ) - timedelta(minutes=20))})

    cron._showing_reminders()

    assert wired.sent == []


# ------------------------------------------------------------ who is skipped

def test_a_leased_home_never_summons_the_renter(wired):
    """A reminder at a home that has since leased would send someone across
    the valley to nothing."""
    wired({THREAD: booked_thread(property_address=LEASED)},
          showings={EVENT: showing(address=LEASED)})

    cron._showing_reminders()

    assert wired.sent == []


def test_the_blocklist_matches_without_the_city_and_zip(wired):
    """Thread docs carry the full mailing address; the blocklist carries the
    street line only."""
    wired({THREAD: booked_thread(
        property_address="3309 E San Remo Ave, Gilbert, AZ 85234")})

    cron._showing_reminders()

    assert wired.sent == []


def test_an_alex_owned_thread_is_not_talked_over(wired):
    wired({THREAD: booked_thread(alex_owned=True)})

    cron._showing_reminders()

    assert wired.sent == []


def test_a_thread_with_no_event_is_skipped(wired):
    wired({THREAD: booked_thread(event_id=None)})

    cron._showing_reminders()

    assert wired.sent == []


def test_only_booked_threads_are_reminded(wired):
    wired({THREAD: booked_thread(state=ledger.OFFERED)})

    cron._showing_reminders()

    assert wired.sent == []


# ------------------------------------------------------- who meets the renter

def test_the_reminder_names_the_agent_on_the_booking_not_the_stale_thread(wired):
    """2026-10-23: the reminder read `agent` off the thread doc, which goes
    stale on reassignment, and named Rhett for a tour Jace was running.
    zillow_showings is the calendar projection and wins."""
    wired({THREAD: booked_thread(agent="Rhett Lueck")},
          showings={EVENT: showing(agent_name="Jace Johnson")})

    cron._showing_reminders()

    body = wired.sent[0]["body"]
    assert "Jace Johnson will meet you there" in body
    assert "Rhett" not in body


def test_a_showing_with_no_agent_recorded_falls_back_to_alex(wired):
    thread = booked_thread()
    del thread["agent"]
    wired({THREAD: thread}, showings={EVENT: showing(agent_name=None)})

    cron._showing_reminders()

    assert "I'll meet you there" in wired.sent[0]["body"]


# ------------------------------------------------- healing a half-booked doc

def test_a_manual_booking_with_no_time_on_the_thread_is_healed_and_reminded(wired):
    """Poke-approved manual bookings reach BOOKED with event_id set and
    booked_start_iso None (Jessica, 2026-08-28). The showings ledger knows the
    time, so read it there and write it back rather than skipping the one
    renter who actually has a tour today."""
    thread = booked_thread(booked_start_iso=None, agent=None)
    start_iso = (datetime.now(AZ_TZ) + timedelta(hours=2)).isoformat()
    fake = wired({THREAD: thread},
                 showings={EVENT: showing(start_iso=start_iso,
                                          agent_name="Jace Johnson")})

    cron._showing_reminders()

    healed = fake.data["zillow_threads"][THREAD]
    assert healed["booked_start_iso"] == start_iso
    assert healed["agent"] == "Jace Johnson"
    body = wired.sent[0]["body"]
    assert datetime.fromisoformat(start_iso).astimezone(AZ_TZ).strftime("%-I:%M %p") in body
    assert "Jace Johnson will meet you there" in body


def test_no_time_anywhere_means_no_reminder_rather_than_a_blank_one(wired):
    wired({THREAD: booked_thread(booked_start_iso=None)},
          showings={EVENT: showing(start_iso=None)})

    cron._showing_reminders()

    assert wired.sent == []


def test_an_unparseable_booked_time_is_skipped_not_crashed(wired):
    wired({THREAD: booked_thread(booked_start_iso="tomorrow at 5")},
          showings={})

    cron._showing_reminders()

    assert wired.sent == []


# -------------------------------------------------------- blocklist failures

def test_a_missing_blocklist_doc_does_not_mute_every_reminder(wired):
    """blocked_addresses falls back to [] when the config doc is absent - no
    blocklist must never mean "block everything"."""
    wired({THREAD: booked_thread()}, config=None)

    cron._showing_reminders()

    assert len(wired.sent) == 1
    assert ADDRESS in wired.sent[0]["body"]


# --------------------------------------------------------------- many tours

def test_every_booked_renter_is_reminded_not_just_the_first(wired):
    """No limit on the query: BOOKED never drains, and Firestore returns the
    oldest 50 by id, so a cap would mute every new tour."""
    second_thread = "19a7c0be55d4f099"
    second_event = "2b4d6f8h0j2l4n6p8r0t2v"
    start_iso = (datetime.now(AZ_TZ) + timedelta(hours=1, minutes=30)).isoformat()
    wired(
        {THREAD: booked_thread(),
         second_thread: booked_thread(
             event_id=second_event, renter_name="Marcus",
             relay_email="marcus.t.9p2x@convo.zillow.com",
             property_address="12831 W Fairmont Ave, Litchfield Park, AZ 85340",
             booked_start_iso=start_iso)},
        showings={EVENT: showing(),
                  second_event: showing(agent_name="Rhett Lueck",
                                        start_iso=start_iso,
                                        address="12831 W Fairmont Ave, Litchfield Park, AZ 85340")},
        config={"blocked_addresses": ["3309 E San Remo Ave"]},
    )

    cron._showing_reminders()

    assert len(wired.sent) == 2
    by_thread = {m["thread_id"]: m for m in wired.sent}
    assert by_thread[second_thread]["relay"] == "marcus.t.9p2x@convo.zillow.com"
    assert by_thread[second_thread]["body"].startswith("Hi Marcus,")
    assert "Rhett Lueck will meet you there" in by_thread[second_thread]["body"]
    assert by_thread[second_thread]["stage"] == f"reminder_2h__{second_event}"
