"""What a cancelling renter is actually emailed, and what happens when the
calendar will not cooperate.

`responder.handle_cancellation` had three tests (test_audit_regressions),
and all three replace `send_stage` with a recorder - so no test has ever
looked at the email a cancelling renter receives, and two branches that
decide whether a human is told about a dangling showing had no test at all:

  * remove_renter_or_cancel returning "kept-unparsed": the event is KEPT on
    purpose and somebody has to untangle it by hand. If that urgent ping is
    lost, a ghost showing stays on the calendar and an agent drives out to
    a renter who canceled.
  * remove_renter_or_cancel or the post-cancel slot lookup raising: the
    renter must still get an answer. A Composio blip is not a reason to
    leave someone who just canceled in silence.

Every test drives the real responder.handle_cancellation through the real
send_stage and the real templates; only Gmail, Firestore, the calendar API
and the LLM are replaced (the harness from test_book_renter_windows).
"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import calendar_logic as cal  # noqa: E402
import responder  # noqa: E402
import rules  # noqa: E402
import templates as T  # noqa: E402
from test_book_renter_windows import _wire  # noqa: E402

AZ = rules.AZ_TZ
ADDR = "1294 E Apricot Ln, Gilbert, AZ, 85298"
RELAY = "relay@convo.zillow.com"
NAME = "Jamie"
MID = "m-cancel"
EVENT = "evAPRICOT315"
FRI_11AM = datetime(2026, 8, 22, 11, 0, tzinfo=AZ)   # Jamie's dead battery


def _doc(**over):
    doc = {"renter_name": NAME, "property_address": ADDR,
           "relay_email": RELAY, "state": responder.ledger.BOOKED,
           "event_id": EVENT, "offered_event_id": EVENT,
           "offered_start_iso": datetime(2026, 8, 22, 15, 15,
                                         tzinfo=AZ).isoformat()}
    doc.update(over)
    return doc


def _wire_cancel(monkeypatch, remove="removed", events=(), slots=None):
    calls = _wire(monkeypatch, FRI_11AM, {}, events=events, msgs=[])
    calls.update(labels=[], removed=[], nh_kw=[], sent=[])

    def _remove(event_id, name):
        calls["removed"].append((event_id, name))
        if isinstance(remove, Exception):
            raise remove
        return remove

    monkeypatch.setattr(responder.cal, "remove_renter_or_cancel", _remove)
    monkeypatch.setattr(responder.gm, "modify_labels",
                        lambda t, add, rem: calls["labels"].append((add, rem)))
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda t, s, m: calls["sent"].append((s, m)) or "acquired")
    monkeypatch.setattr(responder, "needs_human",
                        lambda *a, **k: calls["nh"].append(a)
                        or calls["nh_kw"].append(k))
    if slots is not None:
        monkeypatch.setattr(responder.cal, "find_existing_showings", slots)
    return calls


def _cancel(doc=None, cls=None):
    return responder.handle_cancellation(
        "t-jamie", doc if doc is not None else _doc(), NAME, RELAY, MID,
        cls=cls or {}, address=ADDR)


# ------------------------------------------- the ordinary cancel, end to end

def test_a_cancel_is_answered_and_the_booking_is_cleared(monkeypatch):
    calls = _wire_cancel(monkeypatch, slots=lambda a: [])

    out = _cancel()

    assert out == "sent"
    # Her event is edited/deleted against the thread's own renter name.
    assert calls["removed"] == [(EVENT, NAME)]
    # The real reschedule body: calendar cleared, why, rebook, windows.
    assert calls["replies"] == [T.reschedule_after_cancel(NAME, False, None)]
    body = calls["replies"][0]
    assert "I've taken it off the calendar" in body
    assert "did something change on your end?" in body
    # The thread stops claiming a booking AND stops claiming an offer: a
    # later "yes" must not fold her back into the showing she just canceled.
    state, fields = calls["transitions"][-1]
    assert state == responder.ledger.AWAITING_TIME
    assert fields["event_id"] is None
    assert fields["booked_start_iso"] is None
    assert fields["offered_event_id"] is None
    assert fields["offered_start_iso"] is None
    # Back to waiting on her, not "handled".
    assert calls["labels"] == [([responder.AWAITING_LABEL],
                                [responder.HANDLED_LABEL])]
    assert calls["sent"][0][1]["template"] == "reschedule"


def test_a_renter_who_said_why_is_not_asked_why_again(monkeypatch):
    """Jamie 2026-08-22, dead car battery: she said why in the same message,
    and asking "did something change?" reads like we never read it."""
    calls = _wire_cancel(monkeypatch, slots=lambda a: [])

    out = _cancel(cls={"cancel_reason": "car battery died"})

    assert out == "sent"
    assert calls["replies"] == [T.reschedule_after_cancel(NAME, True, None)]
    body = calls["replies"][0]
    assert "thanks for letting me know" in body
    assert "did something change" not in body


# --------------------------- the next showing at the home, by its real time

def test_the_next_showing_at_the_home_is_offered_by_its_real_time(monkeypatch):
    """Consolidate first: another showing at this house is already on the
    calendar, so the reschedule offers that exact time instead of nothing.
    The real find_existing_showings reads a production-shaped event."""
    start = (datetime.now(AZ) + timedelta(days=3)).replace(
        hour=15, minute=0, second=0, microsecond=0)
    event = {
        "id": "evAPRICOT_NEXT",
        "summary": "Showing — 1294 E Apricot Ln with Angela",
        "location": ADDR,
        "description": ("Zillow inquiry.\nInquirers: Angela.\n"
                        "Agent: Alex Foley (alex@azfoleyhomes.com)."),
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(minutes=30)).isoformat()},
    }
    calls = _wire_cancel(monkeypatch, events=[event])
    when_human = cal.fmt_showing_time(start)

    out = _cancel()

    assert out == "sent"
    assert calls["replies"] == [
        T.reschedule_after_cancel(NAME, False, when_human)]
    body = calls["replies"][0]
    assert when_human in body, "the renter must see the actual time offered"
    assert "say the word and I'll put you back in" in body
    # The offer is armed so her "yes" folds her into THAT event.
    state, fields = calls["transitions"][-1]
    assert state == responder.ledger.OFFERED
    assert fields["offered_event_id"] == "evAPRICOT_NEXT"
    assert fields["offered_start_iso"] == start.isoformat()
    assert fields["event_id"] is None


def test_her_own_canceled_event_is_never_offered_back_to_her(monkeypatch):
    """The only showing left at the house is the one she just canceled, so
    there is nothing to consolidate into."""
    start = (datetime.now(AZ) + timedelta(days=3)).replace(
        hour=15, minute=0, second=0, microsecond=0)
    own = {"id": EVENT, "summary": "Showing — 1294 E Apricot Ln with Jamie",
           "location": ADDR, "description": "Inquirers: Jamie.",
           "start": {"dateTime": start.isoformat()},
           "end": {"dateTime": (start + timedelta(minutes=30)).isoformat()}}
    calls = _wire_cancel(monkeypatch, events=[own])

    out = _cancel()

    assert out == "sent"
    assert calls["replies"] == [T.reschedule_after_cancel(NAME, False, None)]
    assert calls["transitions"][-1][0] == responder.ledger.AWAITING_TIME


# ------------------------- an event we dare not edit: tell a human, urgently

def test_an_unparseable_event_is_escalated_urgently_and_she_still_hears_back(monkeypatch):
    """"kept-unparsed" means the event stayed on the calendar on purpose
    (8/21: a shared event was deleted by a parser that did not understand
    it). Somebody has to clean it up, or an agent drives out to a renter who
    canceled - and she still gets her reply either way."""
    calls = _wire_cancel(monkeypatch, remove="kept-unparsed", slots=lambda a: [])

    out = _cancel()

    assert out == "sent"
    assert calls["replies"] == [T.reschedule_after_cancel(NAME, False, None)]
    thread_id, name, address, note = calls["nh"][0]
    assert (thread_id, name, address) == ("t-jamie", NAME, ADDR)
    assert "couldn't" in note and "clean it up by hand" in note
    assert calls["nh_kw"][0].get("urgent") is True, "a ghost showing is urgent"


# ------------------------------ a broken dependency must not swallow a reply

def test_a_calendar_outage_still_answers_the_renter(monkeypatch):
    calls = _wire_cancel(monkeypatch, remove=RuntimeError("Composio 503"),
                         slots=lambda a: [])

    out = _cancel()

    assert out == "sent"
    assert calls["removed"] == [(EVENT, NAME)]                  # tried
    assert calls["replies"] == [T.reschedule_after_cancel(NAME, False, None)]
    assert calls["transitions"][-1][0] == responder.ledger.AWAITING_TIME


def test_a_failed_slot_lookup_still_answers_the_renter(monkeypatch):
    def boom(address):
        raise RuntimeError("calendar list 500")

    calls = _wire_cancel(monkeypatch, slots=boom)

    out = _cancel()

    assert out == "sent"
    # No slot could be read, so no time is promised and no offer is armed.
    assert calls["replies"] == [T.reschedule_after_cancel(NAME, False, None)]
    assert calls["transitions"][-1][0] == responder.ledger.AWAITING_TIME


def test_a_cancel_with_no_event_still_answers_and_clears_state(monkeypatch):
    calls = _wire_cancel(monkeypatch, slots=lambda a: [])

    out = _cancel(doc=_doc(event_id=None))

    assert out == "sent"
    assert calls["removed"] == []
    assert calls["replies"] == [T.reschedule_after_cancel(NAME, False, None)]
    assert calls["transitions"][-1][0] == responder.ledger.AWAITING_TIME


# --------------------------- a blocked reply still must not leave a booking

def test_a_blocked_reply_still_clears_the_dead_booking(monkeypatch):
    """The showing is off the calendar whatever the review gate decides, so
    the thread must not keep claiming it (bug-echo 2026-08-27)."""
    calls = _wire_cancel(monkeypatch, slots=lambda a: [])
    monkeypatch.setattr(responder, "review_gate",
                        lambda t, body, template, msgs=None: (False, "tone"))

    out = _cancel()

    assert out == "no-send:review-blocked"
    assert calls["replies"] == []
    state, fields = calls["transitions"][-1]
    assert state == responder.ledger.AWAITING_TIME
    assert fields["event_id"] is None
    assert fields["offered_event_id"] is None
