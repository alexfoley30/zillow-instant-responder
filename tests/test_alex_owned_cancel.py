"""An alex_owned thread: the service never writes to the renter, but a
cancellation still has to clear the calendar and tell Alex.

`responder.handle_alex_owned_reply` had no test of its own. It is the only
path that reacts when a renter cancels a tour on a thread Alex is working by
hand, and it does three things that cost real money when they go wrong:

  * it edits or deletes the calendar event somebody is about to drive to,
  * it clears the booking off the thread doc, and
  * it raises the needs-you escalation that is Alex's ONLY notice.

Protocol set by Alex 2026-08-05 after Natalie/Apricot canceled into silence:
clear the calendar first, ask why, nudge to reschedule - and never let the
service put words on a thread Alex owns.

Every test drives the real responder.handle_alex_owned_reply; only Gmail,
Firestore, the calendar API and the LLM are replaced (the harness from
test_book_renter_windows).
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import responder  # noqa: E402
import rules  # noqa: E402
from test_book_renter_windows import _cls, _wire  # noqa: E402

AZ = rules.AZ_TZ
ADDR = "1294 E Apricot Ln, Gilbert, AZ, 85298"
RELAY = "relay@convo.zillow.com"

# Saturday 2026-08-29, 8:10am: Natalie writes the morning of a 10:30 tour.
SAT_810AM = datetime(2026, 8, 29, 8, 10, tzinfo=AZ)
SAT_1030AM = datetime(2026, 8, 29, 10, 30, tzinfo=AZ)

CANCELS = "I'm so sorry, something came up this morning and I can't make it."
ASKS = "Does the home come with a washer and dryer?"


def _doc(**over):
    doc = {"renter_name": "Natalie", "property_address": ADDR,
           "relay_email": RELAY, "alex_owned": True,
           "state": responder.ledger.BOOKED, "event_id": "evAPRICOT1030",
           "booked_start_iso": SAT_1030AM.isoformat(), "agent": "Alex Foley"}
    doc.update(over)
    return doc


def _msgs():
    return [
        {"id": "m-1", "from": "renter", "text": "Can I see it Saturday?"},
        {"id": "a-1", "from": "alex",
         "text": "Saturday 10:30 works, I'll meet you there. - Alex"},
        {"id": "m-cancel", "from": "renter", "text": CANCELS},
    ]


def _wire_owned(monkeypatch, now, text, cls, msgs=None, remove="canceled"):
    """The shared harness plus the three recorders this path needs: the
    calendar mutation, the label swap and the shadow mirror."""
    msgs = msgs if msgs is not None else _msgs()
    calls = _wire(monkeypatch, now, {text: cls}, msgs=msgs)
    calls.update(removed=[], labels=[], outcomes=[], shadows=[], nh_kw=[])

    def _remove(event_id, name):
        calls["removed"].append((event_id, name))
        if isinstance(remove, Exception):
            raise remove
        return remove

    monkeypatch.setattr(responder.cal, "remove_renter_or_cancel", _remove)
    monkeypatch.setattr(responder.gm, "modify_labels",
                        lambda t, add, rem: calls["labels"].append((add, rem)))
    monkeypatch.setattr(responder.ledger, "record_message_outcome",
                        lambda mid, outcome, cls=None, extra=None:
                        calls["outcomes"].append((mid, outcome, cls)))
    monkeypatch.setattr(responder.ledger, "write_shadow",
                        lambda t, s, p: calls["shadows"].append(p))
    monkeypatch.setattr(responder, "needs_human",
                        lambda *a, **k: calls["nh"].append(a)
                        or calls["nh_kw"].append(k))
    return calls


# ------------------------------------------- the cancellation Alex must hear

def test_cancellation_clears_calendar_and_state_and_pings_without_emailing(monkeypatch):
    calls = _wire_owned(monkeypatch, SAT_810AM, CANCELS, _cls("cancellation", []))

    out = responder.handle_alex_owned_reply(
        "t-natalie", _doc(), _msgs(), CANCELS, "m-cancel")

    assert out == "no-send:alex-owned-cancel"
    # The calendar clears against the booked event and the thread's renter.
    assert calls["removed"] == [("evAPRICOT1030", "Natalie")]
    # The service never puts words on a thread Alex is working himself.
    assert calls["replies"] == []
    # The booking is gone from the thread, not just the calendar: a later
    # "yes" must not fold her back into the showing she just canceled.
    state, fields = calls["transitions"][-1]
    assert state == responder.ledger.AWAITING_TIME
    assert fields["event_id"] is None
    assert fields["booked_start_iso"] is None
    # The thread goes back to needing a reply, not staying "handled".
    assert calls["labels"] == [([responder.NEEDS_REPLY_LABEL],
                                [responder.HANDLED_LABEL])]
    # Alex's only notice: who, where, and what he has to do next.
    thread_id, name, address, note = calls["nh"][0]
    assert (thread_id, name, address) == ("t-natalie", "Natalie", ADDR)
    assert "canceled the booked showing" in note
    assert "calendar cleared" in note
    assert "ask why" in note and "offer a new time" in note


def test_the_cancellation_is_recorded_against_the_message(monkeypatch):
    calls = _wire_owned(monkeypatch, SAT_810AM, CANCELS, _cls("cancellation", []))

    responder.handle_alex_owned_reply(
        "t-natalie", _doc(), _msgs(), CANCELS, "m-cancel")

    message_id, outcome, cls = calls["outcomes"][0]
    assert (message_id, outcome) == ("m-cancel", "classified")
    assert cls["intent"] == "cancellation"


# --------------------------------------- everything else is Alex's to answer

def test_a_question_on_an_alex_owned_thread_is_left_entirely_alone(monkeypatch):
    msgs = _msgs()[:2] + [{"id": "m-q", "from": "renter", "text": ASKS}]
    calls = _wire_owned(monkeypatch, SAT_810AM, ASKS,
                        _cls("question", [], question=ASKS), msgs=msgs)

    out = responder.handle_alex_owned_reply(
        "t-natalie", _doc(), msgs, ASKS, "m-q")

    assert out == "skipped:alex-owned"
    assert calls["removed"] == []       # his renter's tour stays on the calendar
    assert calls["replies"] == []
    assert calls["transitions"] == []
    assert calls["labels"] == []
    assert calls["nh"] == []


def test_an_unbooked_alex_owned_thread_never_reaches_the_calendar(monkeypatch):
    """No event and not BOOKED: there is nothing to clear, and a "cancel"
    here is a decline on a thread Alex is already handling."""
    doc = _doc(state=responder.ledger.AWAITING_TIME, event_id=None,
               booked_start_iso=None)
    calls = _wire_owned(monkeypatch, SAT_810AM, CANCELS, _cls("cancellation", []))

    out = responder.handle_alex_owned_reply(
        "t-natalie", doc, _msgs(), CANCELS, "m-cancel")

    assert out == "skipped:alex-owned"
    assert calls["removed"] == []
    assert calls["replies"] == []
    assert calls["transitions"] == []
    assert calls["nh"] == []


def test_a_booked_thread_whose_event_id_was_lost_still_pings_alex(monkeypatch):
    """Manual/Poke-approved bookings reach BOOKED without an event_id on the
    thread (Jessica, 8/28). Somebody is still driving out, so the escalation
    and the state clear must happen even with no event to delete."""
    doc = _doc(event_id=None)
    calls = _wire_owned(monkeypatch, SAT_810AM, CANCELS, _cls("cancellation", []))

    out = responder.handle_alex_owned_reply(
        "t-natalie", doc, _msgs(), CANCELS, "m-cancel")

    assert out == "no-send:alex-owned-cancel"
    assert calls["removed"] == []       # nothing to delete
    assert calls["transitions"][-1][0] == responder.ledger.AWAITING_TIME
    assert calls["nh"], "Alex must still be told the tour is off"
    assert calls["replies"] == []


# ------------------------------------ a broken dependency must not swallow it

def test_a_calendar_api_failure_still_clears_state_and_pings_alex(monkeypatch):
    calls = _wire_owned(monkeypatch, SAT_810AM, CANCELS, _cls("cancellation", []),
                        remove=RuntimeError("Composio 503"))

    out = responder.handle_alex_owned_reply(
        "t-natalie", _doc(), _msgs(), CANCELS, "m-cancel")

    assert out == "no-send:alex-owned-cancel"
    assert calls["removed"] == [("evAPRICOT1030", "Natalie")]   # tried
    assert calls["transitions"][-1][0] == responder.ledger.AWAITING_TIME
    assert calls["nh"], "a calendar outage must not hide the cancellation"
    assert calls["replies"] == []


def test_a_label_failure_still_clears_state_and_pings_alex(monkeypatch):
    calls = _wire_owned(monkeypatch, SAT_810AM, CANCELS, _cls("cancellation", []))

    def boom(thread_id, add, remove):
        raise RuntimeError("Gmail 500")

    monkeypatch.setattr(responder.gm, "modify_labels", boom)

    out = responder.handle_alex_owned_reply(
        "t-natalie", _doc(), _msgs(), CANCELS, "m-cancel")

    assert out == "no-send:alex-owned-cancel"
    assert calls["transitions"][-1][0] == responder.ledger.AWAITING_TIME
    assert calls["nh"]


# ------------------------------------------------------------------ dry run

def test_dry_run_mirrors_the_cancel_and_touches_nothing(monkeypatch):
    calls = _wire_owned(monkeypatch, SAT_810AM, CANCELS, _cls("cancellation", []))
    monkeypatch.setattr(responder, "dry_run", lambda: True)

    out = responder.handle_alex_owned_reply(
        "t-natalie", _doc(), _msgs(), CANCELS, "m-cancel")

    assert out == "shadowed"
    assert calls["shadows"] == [{
        "would_calendar": {"cancel": True, "event_id": "evAPRICOT1030"},
        "would_poke": "alex-owned cancellation"}]
    assert calls["removed"] == []
    assert calls["transitions"] == []
    assert calls["replies"] == []
    assert calls["nh"] == []
