"""cron._nudge_and_close - the only loop that emails a renter nobody is
talking to, and the one that closes threads out.

It had no tests at all, while every branch in it writes Firestore or mails a
renter: the 48h nudge (once per thread, ever), the 7-day close, the
leased-address short-circuit (alondra, 2026-08-04: the sweep told her the home
was rented and the nudge re-invited her to tour it), and the thread re-read
that stops a nudge landing on top of a reply we missed. _age_needs_human runs
inside the same call and is covered here too.

Real functions, production-shaped documents, in-memory Firestore.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cron  # noqa: E402
import gmail_client as gm  # noqa: E402
import ledger  # noqa: E402
import responder  # noqa: E402
from _firestore_double import FakeFirestore  # noqa: E402

THREAD = "19a7c0be55d4f012"
RELAY = "alondra.r.6b2k@convo.zillow.com"
ADDRESS = "4607 E Weldon Ave, Phoenix, AZ 85018"
LEASED = "1641 E Coronado Rd, Phoenix, AZ 85006"
BLOCKLIST = {"blocked_addresses": ["1641 E Coronado Rd", "3309 E San Remo Ave"]}

# What Composio hands back for a thread: the inquiry through the relay, then
# our own reply from Alex's box.
RENTER_MSG = {"sender": f"Alondra <{RELAY}>", "messageId": "19a7c0be55d4f012"}
OUR_MSG = {"sender": "Alex Foley <alex@azfoleyhomes.com>",
           "messageId": "19a7c0c91b2e8f44"}


def waiting_thread(hours_idle=50, **over):
    """A zillow_threads doc in the shape responder leaves after Template 1."""
    doc = {
        "state": ledger.ACKED,
        "property_address": ADDRESS,
        "renter_name": "Alondra",
        "relay_email": RELAY,
        "last_action_at": datetime.now(timezone.utc) - timedelta(hours=hours_idle),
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
    monkeypatch.setattr(gm, "fetch_thread", lambda t: [RENTER_MSG, OUR_MSG])

    def _build(threads, config=BLOCKLIST, msgs=None):
        if msgs is not None:
            monkeypatch.setattr(gm, "fetch_thread", lambda t: msgs)
        fake = FakeFirestore({
            "zillow_threads": threads,
            "zillow_config": {"properties": config} if config is not None else {},
        })
        monkeypatch.setattr(ledger, "init_db", lambda: fake)
        return fake

    _build.sent = sent
    return _build


# ------------------------------------------------------------- the 48h nudge

def test_a_lead_idle_two_days_gets_one_nudge(wired):
    fake = wired({THREAD: waiting_thread()})

    cron._nudge_and_close()

    assert len(wired.sent) == 1
    msg = wired.sent[0]
    assert msg["thread_id"] == THREAD
    assert msg["stage"] == "nudge"
    assert msg["relay"] == RELAY
    assert msg["meta"]["template"] == "nudge"
    body = msg["body"]
    assert body.startswith("Hi Alondra,")
    assert f"Just checking back in about {ADDRESS}" in body
    assert "What day and time is good for you?" in body
    # the flag that makes it once-ever
    assert fake.data["zillow_threads"][THREAD]["nudged"] is True


def test_a_lead_idle_one_day_is_left_alone(wired):
    fake = wired({THREAD: waiting_thread(hours_idle=30)})

    cron._nudge_and_close()

    assert wired.sent == []
    assert fake.data["zillow_threads"][THREAD]["state"] == ledger.ACKED


def test_a_thread_already_nudged_is_never_nudged_again(wired):
    wired({THREAD: waiting_thread(hours_idle=100, nudged=True)})

    cron._nudge_and_close()

    assert wired.sent == []


def test_offered_and_awaiting_time_threads_are_nudged_too(wired):
    second, third = "19a7c0be55d4f055", "19a7c0be55d4f077"
    wired({
        THREAD: waiting_thread(state=ledger.OFFERED),
        second: waiting_thread(state=ledger.AWAITING_TIME, renter_name="Marcus",
                               relay_email="marcus.t.9p2x@convo.zillow.com"),
        third: waiting_thread(state=ledger.BOOKED, renter_name="Jessica"),
    })

    cron._nudge_and_close()

    nudged = {m["thread_id"] for m in wired.sent}
    assert nudged == {THREAD, second}, "a booked renter is not a stale lead"


def test_a_thread_with_no_timestamps_is_skipped_rather_than_nudged(wired):
    doc = waiting_thread()
    del doc["last_action_at"]
    wired({THREAD: doc})

    cron._nudge_and_close()

    assert wired.sent == []


# ---------------------------------------------------- never nudge over a reply

def test_a_renter_who_already_replied_is_not_nudged(wired):
    """alondra's other failure mode: the renter answered through a path the
    webhook missed, and the nudge talked straight over it. The thread itself
    is the source of truth, re-read right before sending."""
    wired({THREAD: waiting_thread()},
          msgs=[OUR_MSG, dict(RENTER_MSG, messageId="19a7c0d44f5a1b22")])

    cron._nudge_and_close()

    assert wired.sent == []


def test_a_thread_that_cannot_be_fetched_is_not_nudged_blind(wired, monkeypatch):
    def _boom(thread_id):
        raise RuntimeError("Composio 503")

    wired({THREAD: waiting_thread()})
    monkeypatch.setattr(gm, "fetch_thread", _boom)

    cron._nudge_and_close()

    assert wired.sent == []


def test_a_thread_with_no_relay_address_is_skipped(wired):
    wired({THREAD: waiting_thread(relay_email="")},
          msgs=[{"sender": "Alex Foley <alex@azfoleyhomes.com>",
                 "messageId": "19a7c0c91b2e8f44"}])

    cron._nudge_and_close()

    assert wired.sent == []


# ------------------------------------------------------- the leased home rule

def test_a_leased_home_is_closed_out_instead_of_nudged(wired):
    fake = wired({THREAD: waiting_thread(property_address=LEASED)})

    cron._nudge_and_close()

    assert wired.sent == [], "never re-invite someone to a home that is gone"
    assert fake.data["zillow_threads"][THREAD]["state"] == ledger.LEASED


def test_a_leased_home_is_closed_even_before_the_48h_mark(wired):
    fake = wired({THREAD: waiting_thread(hours_idle=2, property_address=LEASED)})

    cron._nudge_and_close()

    assert fake.data["zillow_threads"][THREAD]["state"] == ledger.LEASED
    assert wired.sent == []


# ------------------------------------------------------------ the 7-day close

def test_a_dead_lead_closes_silently_after_seven_days(wired):
    fake = wired({THREAD: waiting_thread(hours_idle=24 * 8)})

    cron._nudge_and_close()

    assert wired.sent == [], "the close is a state change, not an email"
    doc = fake.data["zillow_threads"][THREAD]
    assert doc["state"] == ledger.CLOSED
    assert doc["closed_reason"] == "stale-7d"


def test_alex_owned_threads_are_never_touched(wired):
    fake = wired({THREAD: waiting_thread(hours_idle=24 * 10, alex_owned=True)})

    cron._nudge_and_close()

    assert wired.sent == []
    assert fake.data["zillow_threads"][THREAD]["state"] == ledger.ACKED


# ------------------------------------------------- NEEDS_HUMAN housekeeping

def test_a_needs_human_thread_at_a_leased_home_flips_to_leased(wired):
    fake = wired({THREAD: waiting_thread(hours_idle=1,
                                         state=ledger.NEEDS_HUMAN,
                                         property_address=LEASED)})

    cron._nudge_and_close()

    doc = fake.data["zillow_threads"][THREAD]
    assert doc["state"] == ledger.LEASED
    assert doc["closed_reason"] == "needs-human-at-leased"
    assert wired.sent == []


def test_an_unresolved_needs_human_thread_closes_after_seven_days(wired):
    fake = wired({THREAD: waiting_thread(hours_idle=24 * 9,
                                         state=ledger.NEEDS_HUMAN)})

    cron._nudge_and_close()

    doc = fake.data["zillow_threads"][THREAD]
    assert doc["state"] == ledger.CLOSED
    assert doc["closed_reason"] == "needs-human-stale-7d"


def test_a_fresh_needs_human_thread_keeps_waiting_for_alex(wired):
    fake = wired({THREAD: waiting_thread(hours_idle=24 * 3,
                                         state=ledger.NEEDS_HUMAN)})

    cron._nudge_and_close()

    assert fake.data["zillow_threads"][THREAD]["state"] == ledger.NEEDS_HUMAN


def test_an_alex_owned_needs_human_thread_is_left_for_him(wired):
    fake = wired({THREAD: waiting_thread(hours_idle=24 * 30,
                                         state=ledger.NEEDS_HUMAN,
                                         alex_owned=True)})

    cron._nudge_and_close()

    assert fake.data["zillow_threads"][THREAD]["state"] == ledger.NEEDS_HUMAN
