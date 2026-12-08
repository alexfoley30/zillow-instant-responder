"""A renter's yes books the showing they said yes to (2026-12-05 to 12-07,
4627 E Night Glow Dr).

Three showings sat on the calendar at one house: Monday 12/7 10:00 (the one
every first reply offered), Monday 11:00 (made by hand for Ashley) and Thursday
12/10 10:30. In three days the review gate held four drafted replies that
named a time the renter never agreed to, and Alex got an "URGENT same-day"
text for each:

  Tara   12/5 3:21pm  offered the 10:00, Alex wrote her by hand about "Monday
                      at 10:00 AM and 11:00 AM", she said "Let's do 11:00 am
                      Monday". Draft: booked for 10:00.
  Tom    12/7 8:16am  booked 10:00, answered the reminder "Good Morning... Yes
                      we will be there". Draft: booked for 11:00.
  Ashley 12/7 1:01pm  we proposed Tuesday 12:00 / 12:30, she said "Let's do
                      tomorrow at 12!". Draft: booked for Thursday 10:30.
  Ashley 12/5 10:49am offered the 10:00, she said "12 or later ... maybe
                      11:30 or even 11 on Monday". Draft: pushed 10:00 again.

Thread docs, renter texts and classifier output below are the production
records (Firestore zillow_threads / zillow_messages, the Gmail threads, the
calendar), with surnames, the relay address, event ids and the gate code
taken out. Every test drives the real responder.handle_reply; only Gmail,
Firestore, the calendar API and the LLM are replaced (the harness from
test_book_renter_windows)."""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import responder  # noqa: E402
import rules  # noqa: E402
import templates as T  # noqa: E402
from test_book_renter_windows import _cand, _cls, _wire  # noqa: E402

AZ = rules.AZ_TZ
ADDR = "4627 E Night Glow Dr, Cave Creek, AZ, 85331"
RELAY = "relay@convo.zillow.com"
MON_10 = datetime(2026, 12, 7, 10, 0, tzinfo=AZ)
MON_11 = datetime(2026, 12, 7, 11, 0, tzinfo=AZ)
TUE_12 = datetime(2026, 12, 8, 12, 0, tzinfo=AZ)
TUE_1230 = datetime(2026, 12, 8, 12, 30, tzinfo=AZ)
THU_1030 = datetime(2026, 12, 10, 10, 30, tzinfo=AZ)


def _showing(event_id, start, summary, desc):
    return {"id": event_id, "summary": summary, "description": desc,
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(minutes=30)).isoformat()}}


JACE = f"Agent: Jace Johnson ({rules.JACE['email']})."
# The three events as the calendar held them (summary + description shapes).
EV_MON_10 = _showing("evMON10", MON_10,
                     "Showing — 4627 E Night Glow Dr with Emily (Jace)",
                     f"Zillow inquiry.\nInquirers: Tom, Christine.\n{JACE}")
EV_MON_11 = _showing("evMON11", MON_11,
                     "Showing - 4627 E Night Glow Dr with Ashley (Jace)",
                     f"Zillow inquiry.\nInquirer: Ashley.\n{JACE}")
EV_THU = _showing("evTHU", THU_1030,
                  "Showing — 4627 E Night Glow Dr with Laura",
                  "Zillow inquiry.\nInquirers: Laura.\n"
                  f"Agent: Alex Foley ({rules.ALEX['email']}).")

FIRST_REPLY = T.offer_existing(
    "Tara", ADDR, "Monday, December 7, at 10:00 AM")


def _wire_ng(monkeypatch, now, cls_by_text, msgs, events):
    calls = _wire(monkeypatch, now, cls_by_text, events=events, msgs=msgs)

    class FakeNow(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    # find_existing_showings reads the clock itself (the 2-hour lead).
    monkeypatch.setattr(responder.cal, "datetime", FakeNow)
    monkeypatch.setattr(responder.gm, "msg_time", lambda m: m.get("at"))
    # No zillow_showings doc: the agent comes from the event description.
    monkeypatch.setattr(responder.ledger, "get_showing", lambda event_id: None)
    calls["folded"] = []
    monkeypatch.setattr(
        responder.cal, "fold_renter_into_event",
        lambda ev, name: calls["folded"].append((ev.get("id"), name)) or "ok")
    return calls


# ------------------------------------------------------------------- Tom

def test_yes_to_the_reminder_of_a_booked_tour_books_nothing(monkeypatch):
    """Tom, Mon 12/7 8:16am. Booked into the 10:00 two days earlier; the
    3-hour reminder went out 7:12am. His thread doc still carried the offer
    he was booked from, so the yes read as a live offer; the 10:00 was inside
    the 2-hour lookup floor, so the code took the next showing at the house
    and drafted "You're all set ... 11:00 AM"."""
    text = "Good Morning... Yes we will be there"
    now = datetime(2026, 12, 7, 8, 17, tzinfo=AZ)
    doc = {  # zillow_threads doc as it stood (after the reminder)
        "renter_name": "Tom", "property_address": ADDR, "relay_email": RELAY,
        "state": "BOOKED", "agent": "Alex Foley", "event_id": "evMON10",
        "booked_start_iso": "2026-12-07T10:00:00-07:00",
        "offered_start_iso": "2026-12-07T10:00:00-07:00",
        "offered_event_id": "evMON10",
        "last_reply_template": "showing_reminder_soon",
        "constraints": [], "declined_slots_iso": [],
        "earliest_daily": None, "latest_daily": None,
        "has_open_question": False}
    msgs = [
        {"id": "m-1", "from": "renter", "text": "Monday 10am works for us",
         "at": datetime(2026, 12, 5, 10, 43, tzinfo=AZ)},
        {"id": "a-1", "from": "alex", "text": T.booking_confirmation(
            "Tom", ADDR, "Monday, December 7, at 10:00 AM", "Alex Foley"),
         "at": datetime(2026, 12, 5, 10, 44, tzinfo=AZ)},
        {"id": "a-2", "from": "alex", "text": T.showing_reminder_soon(
            "Tom", ADDR, "today, Monday, December 7, at 10:00 AM",
            "Alex Foley", gate_code="#0000"),
         "at": datetime(2026, 12, 7, 7, 12, tzinfo=AZ)},
        {"id": "m-yes", "from": "renter", "text": text,
         "at": datetime(2026, 12, 7, 8, 16, tzinfo=AZ)}]
    calls = _wire_ng(monkeypatch, now, {text: _cls("accept_offer", [])}, msgs,
                     [EV_MON_10, EV_MON_11, EV_THU])
    out = responder.handle_reply("t-tom", doc, msgs, text, "m-yes")
    assert out == "no-send:booked-confirmation"
    assert calls["replies"] == [] and calls["folded"] == []
    assert calls["reserved"] == []        # was ["booked__<the 11:00 event>"]
    assert calls["nh"] == [] and calls["pings"] == []
    assert calls["transitions"] == []


# ------------------------------------------------------------------ Tara

def test_yes_naming_another_showing_joins_that_showing(monkeypatch):
    """Tara, Sat 12/5 3:21pm. The thread had the 10:00 showing on record as
    the offer; she picked the 11:00 one Alex told her about by hand."""
    text = "Let’s do 11:00 am Monday"
    now = datetime(2026, 12, 5, 15, 22, tzinfo=AZ)
    doc = {  # after Alex's /send-approved answer at 3:20pm
        "renter_name": "Tara", "property_address": ADDR, "relay_email": RELAY,
        "state": "AWAITING_TIME",
        "offered_start_iso": "2026-12-07T10:00:00-07:00",
        "offered_event_id": "evMON10",
        "last_reply_template": "approved_answer",
        "constraints": [], "declined_slots_iso": ["2026-12-07T10:00"],
        "earliest_daily": None, "latest_daily": None}
    cls = _cls("accept_offer", [_cand("2026-12-07", "11:00",
                                      raw="11:00 am Monday")])
    cls["declined_times"] = [
        {"date": "2026-12-06", "time": "11:00", "after": None, "before": None,
         "raw": "Tomorrow 11:00 am?"},
        {"date": "2026-12-06", "time": None, "after": None, "before": None,
         "raw": "Anytime tomorrow?"}]
    msgs = [
        {"id": "m-1", "from": "renter", "text": "I would like to schedule a tour.",
         "at": datetime(2026, 12, 5, 15, 12, tzinfo=AZ)},
        {"id": "a-1", "from": "alex", "text": FIRST_REPLY,
         "at": datetime(2026, 12, 5, 15, 12, 25, tzinfo=AZ)},
        {"id": "m-2", "from": "renter", "text": "Tomorrow 11:00 am?",
         "at": datetime(2026, 12, 5, 15, 14, 16, tzinfo=AZ)},
        {"id": "m-3", "from": "renter", "text": "Anytime tomorrow?",
         "at": datetime(2026, 12, 5, 15, 14, 36, tzinfo=AZ)},
        {"id": "a-2", "from": "alex", "text": T.approved_answer(
            "Tara", "Unfortunately we don't have any availability tomorrow. "
            "We do have showings there Monday at 10:00 AM and 11:00 AM if "
            "either of those works for you."),
         "at": datetime(2026, 12, 5, 15, 20, 29, tzinfo=AZ)},
        {"id": "m-yes", "from": "renter", "text": text,
         "at": datetime(2026, 12, 5, 15, 21, 15, tzinfo=AZ)}]
    calls = _wire_ng(monkeypatch, now, {"11:00 am Monday": cls}, msgs,
                     [EV_MON_10, EV_MON_11, EV_THU])
    out = responder.handle_reply("t-tara", doc, msgs, text, "m-yes")
    assert out == "sent"
    assert calls["folded"] == [("evMON11", "Tara")]   # was the 10:00 event
    assert calls["reserved"] == ["booked__evMON11"]
    assert calls["created"] == []                     # no second 11:00 event
    body = calls["replies"][0]
    assert "You're all set" in body
    assert "Monday, December 7, at 11:00 AM" in body
    assert "10:00 AM" not in body
    st, f = calls["transitions"][-1]
    assert st == responder.ledger.BOOKED
    assert f["booked_start_iso"] == MON_11.isoformat()
    assert calls["nh"] == []


def test_yes_naming_a_time_with_no_showing_books_it_as_their_own(monkeypatch):
    """Same message with no 11:00 on the calendar: her time books as its own
    showing, and the 10:00 she passed over is not offered again."""
    text = "Let’s do 11:00 am Monday"
    now = datetime(2026, 12, 5, 15, 22, tzinfo=AZ)
    doc = {"renter_name": "Tara", "property_address": ADDR,
           "relay_email": RELAY, "state": "AWAITING_TIME",
           "offered_start_iso": "2026-12-07T10:00:00-07:00",
           "offered_event_id": "evMON10",
           "last_reply_template": "approved_answer"}
    cls = _cls("accept_offer", [_cand("2026-12-07", "11:00",
                                      raw="11:00 am Monday")])
    msgs = [{"id": "m-yes", "from": "renter", "text": text,
             "at": datetime(2026, 12, 5, 15, 21, tzinfo=AZ)}]
    calls = _wire_ng(monkeypatch, now, {"11:00 am Monday": cls}, msgs,
                     [EV_MON_10, EV_THU])
    assert responder.handle_reply("t-tara", doc, msgs, text, "m-yes") == "sent"
    assert calls["created"] == [(MON_11, "Alex Foley")]
    assert calls["folded"] == []
    body = calls["replies"][0]
    assert "You're all set" in body and "11:00 AM" in body
    assert "10:00 AM" not in body


# ---------------------------------------------------------------- Ashley

ASHLEY_DOC_MON = {  # zillow_threads doc, Mon 12/7 1:01pm
    "renter_name": "Ashley", "property_address": ADDR, "relay_email": RELAY,
    "state": "NEEDS_HUMAN",
    "proposed_slots_iso": ["2026-12-08T12:00:00-07:00",
                           "2026-12-08T12:30:00-07:00"],
    "constraints": ["only available 12 or later"],
    "offered_start_iso": "2026-12-07T10:00:00-07:00",
    "offered_event_id": "evMON10",        # the first reply's offer, never cleared
    "last_reply_template": "propose_times",
    "earliest_daily": "12:00", "latest_daily": None,
    "declined_slots_iso": ["2026-12-08T12:00", "2026-12-08T12:30"]}


def test_yes_to_times_we_proposed_beats_an_older_showing_offer(monkeypatch):
    """Ashley, Mon 12/7 1:01pm. Two hours earlier we proposed Tuesday 12:00
    and 12:30. The 10:00 offer from Saturday was still on the thread doc, so
    the proposals were skipped; that showing had passed, so the code took the
    next one at the house and drafted "You're all set ... Thursday, December
    10, at 10:30 AM"."""
    text = "Let's do tomorrow at 12!\n\nThank you!"
    now = datetime(2026, 12, 7, 13, 2, tzinfo=AZ)
    cls = _cls("accept_offer", [_cand("2026-12-08", "12:00",
                                      raw="tomorrow at 12")])
    cls.update(earliest_daily="12:00", constraints=["12 or later any day"],
               declined_times=[{"date": "2026-12-07", "time": "11:00",
                                "after": None, "before": None,
                                "raw": "I might be past 11"}])
    msgs = [
        {"id": "a-1", "from": "alex", "text": T.propose_times(
            "Ashley", ["tomorrow, Tuesday, December 8, at 12:00 PM",
                       "tomorrow, Tuesday, December 8, at 12:30 PM"],
            today_closed=True),
         "at": datetime(2026, 12, 7, 11, 14, tzinfo=AZ)},
        {"id": "m-yes", "from": "renter", "text": text,
         "at": datetime(2026, 12, 7, 13, 1, tzinfo=AZ)}]
    calls = _wire_ng(monkeypatch, now, {"tomorrow at 12": cls}, msgs, [EV_THU])
    out = responder.handle_reply("t-ashley", dict(ASHLEY_DOC_MON), msgs, text,
                                 "m-yes")
    assert out == "sent"
    assert calls["created"] == [(TUE_12, "Alex Foley")]
    assert calls["folded"] == []                      # was the Thursday event
    body = calls["replies"][0]
    assert "Tuesday, December 8, at 12:00 PM" in body
    assert "Thursday" not in body and "10:30" not in body
    assert calls["nh"] == []


def test_bare_yes_after_a_proposal_takes_the_proposal(monkeypatch):
    """No time named at all: still the times we just proposed, not the
    showing from an offer three messages back."""
    text = "Yes that works, thank you"
    now = datetime(2026, 12, 7, 13, 2, tzinfo=AZ)
    msgs = [{"id": "m-yes", "from": "renter", "text": text,
             "at": datetime(2026, 12, 7, 13, 1, tzinfo=AZ)}]
    calls = _wire_ng(monkeypatch, now, {text: _cls("accept_offer", [])}, msgs,
                     [EV_THU])
    doc = dict(ASHLEY_DOC_MON, declined_slots_iso=[])
    assert responder.handle_reply("t-ashley", doc, msgs, text,
                                  "m-yes") == "sent"
    assert calls["created"] == [(TUE_12, "Alex Foley")]
    assert calls["folded"] == []


def test_own_time_is_not_snapped_onto_a_showing_they_turned_down(monkeypatch):
    """Ashley, Sat 12/5 10:49am. Offered the Monday 10:00, she answered with
    her own times. 11:00 was bookable, but the adjacency snap pushed the
    10:00 at her again ("just a few minutes different") and the review gate
    held it. Alex booked her for 11:00 by hand three minutes later."""
    text = ("Hi! We can only do 12 or later, so any day works! Maybe we can "
            "try 11:30 or even 11 on Monday. Just let me know!\n\nThank you!")
    now = datetime(2026, 12, 5, 10, 50, tzinfo=AZ)
    doc = {"renter_name": "Ashley", "property_address": ADDR,
           "relay_email": RELAY, "state": "OFFERED",
           "offered_start_iso": "2026-12-07T10:00:00-07:00",
           "offered_event_id": "evMON10",
           "last_reply_template": "offer_existing"}
    cls = _cls("propose_time", [
        _cand("2026-12-07", "11:00", raw="11 on Monday"),
        _cand("2026-12-07", "11:30", raw="11:30 on Monday")])
    cls.update(earliest_daily="12:00", constraints=["12 or later"],
               declined_times=[{
                   "date": "2026-12-07", "time": "10:00", "after": None,
                   "before": None,
                   "raw": "the showing already lined up there on Monday, "
                          "December 7, at 10:00 AM"}])
    msgs = [{"id": "a-1", "from": "alex", "text": T.offer_existing(
                "Ashley", ADDR, "Monday, December 7, at 10:00 AM"),
             "at": datetime(2026, 12, 5, 10, 45, tzinfo=AZ)},
            {"id": "m-2", "from": "renter", "text": text,
             "at": datetime(2026, 12, 5, 10, 49, tzinfo=AZ)}]
    calls = _wire_ng(monkeypatch, now, {"11:30 or even 11": cls}, msgs,
                     [EV_MON_10, EV_THU])
    assert responder.handle_reply("t-ashley", doc, msgs, text,
                                  "m-2") == "sent"
    assert calls["created"] == [(MON_11, "Alex Foley")]
    body = calls["replies"][0]
    assert "You're all set" in body and "11:00 AM" in body
    assert "10:00 AM" not in body                     # was the snap offer
    assert calls["reviews"] == ["booking_new"]


def test_showing_at_their_own_time_still_takes_them(monkeypatch):
    """The 11:00 she asked for already has a showing: she joins it, even
    though 11:00 is before the "12 or later" she also wrote. One event at
    11:00, not two."""
    text = "Maybe we can try 11:30 or even 11 on Monday."
    now = datetime(2026, 12, 5, 10, 50, tzinfo=AZ)
    doc = {"renter_name": "Ashley", "property_address": ADDR,
           "relay_email": RELAY, "state": "OFFERED",
           "offered_start_iso": "2026-12-07T10:00:00-07:00",
           "offered_event_id": "evMON10",
           "last_reply_template": "offer_existing"}
    cls = _cls("propose_time", [_cand("2026-12-07", "11:00",
                                      raw="11 on Monday")])
    cls.update(earliest_daily="12:00", declined_times=[{
        "date": "2026-12-07", "time": "10:00", "after": None, "before": None,
        "raw": "the showing already lined up"}])
    msgs = [{"id": "m-2", "from": "renter", "text": text, "at": now}]
    calls = _wire_ng(monkeypatch, now, {"11:30 or even 11": cls}, msgs,
                     [EV_MON_10, EV_MON_11, EV_THU])
    assert responder.handle_reply("t-ashley", doc, msgs, text,
                                  "m-2") == "sent"
    assert calls["folded"] == [("evMON11", "Ashley")]
    assert calls["created"] == []
    assert "11:00 AM" in calls["replies"][0]


def test_calendar_down_on_a_yes_goes_to_alex(monkeypatch):
    text = "Yes that works"
    now = datetime(2026, 12, 5, 15, 0, tzinfo=AZ)
    msgs = [{"id": "m-yes", "from": "renter", "text": text, "at": now}]
    calls = _wire_ng(monkeypatch, now, {text: _cls("accept_offer", [])}, msgs,
                     [EV_MON_10])

    def boom(*a, **k):
        raise RuntimeError("calendar down")

    monkeypatch.setattr(responder.cal, "find_existing_showings", boom)
    out = responder.handle_reply("t-lisa", _offered_doc("evMON10", MON_10),
                                 msgs, text, "m-yes")
    assert out == "no-send:accept-without-event"
    assert calls["replies"] == [] and len(calls["nh"]) == 1


# --------------------------------------------- book_accepted_offer itself

def _offered_doc(event_id, start):
    return {"renter_name": "Lisa", "property_address": ADDR,
            "relay_email": RELAY, "state": "OFFERED",
            "offered_start_iso": start.isoformat(),
            "offered_event_id": event_id,
            "last_reply_template": "offer_existing"}


def test_yes_to_the_third_showing_at_the_house_joins_the_third(monkeypatch):
    """The lookup stopped at two showings, so an offer of the third one
    (Thursday, behind Monday's two) was never found and the yes joined the
    first."""
    text = "Yes that works"
    now = datetime(2026, 12, 5, 15, 0, tzinfo=AZ)
    msgs = [{"id": "m-yes", "from": "renter", "text": text, "at": now}]
    calls = _wire_ng(monkeypatch, now, {text: _cls("accept_offer", [])}, msgs,
                     [EV_MON_10, EV_MON_11, EV_THU])
    out = responder.handle_reply("t-lisa", _offered_doc("evTHU", THU_1030),
                                 msgs, text, "m-yes")
    assert out == "sent"
    assert calls["folded"] == [("evTHU", "Lisa")]
    assert "Thursday, December 10, at 10:30 AM" in calls["replies"][0]


def test_yes_to_a_showing_that_is_gone_never_joins_another(monkeypatch):
    """The offered showing came off the calendar. The yes goes to Alex; it
    does not land on whatever else is booked at the house."""
    text = "Yes that works"
    now = datetime(2026, 12, 5, 15, 0, tzinfo=AZ)
    msgs = [{"id": "m-yes", "from": "renter", "text": text, "at": now}]
    calls = _wire_ng(monkeypatch, now, {text: _cls("accept_offer", [])}, msgs,
                     [EV_MON_11, EV_THU])
    out = responder.handle_reply("t-lisa", _offered_doc("evMON10", MON_10),
                                 msgs, text, "m-yes")
    assert out == "no-send:offered-showing-gone"
    assert calls["folded"] == [] and calls["replies"] == []
    assert calls["reserved"] == []
    assert len(calls["nh"]) == 1 and "book by hand" in calls["nh"][0][3]


def test_offered_showing_remade_at_the_same_time_still_books(monkeypatch):
    """Deleted and created again (new id, same start): still the showing
    they said yes to."""
    text = "Yes that works"
    now = datetime(2026, 12, 5, 15, 0, tzinfo=AZ)
    msgs = [{"id": "m-yes", "from": "renter", "text": text, "at": now}]
    calls = _wire_ng(monkeypatch, now, {text: _cls("accept_offer", [])}, msgs,
                     [EV_MON_10, EV_THU])
    out = responder.handle_reply("t-lisa", _offered_doc("evOLD", MON_10),
                                 msgs, text, "m-yes")
    assert out == "sent"
    assert calls["folded"] == [("evMON10", "Lisa")]


def test_week_off_date_on_a_yes_is_still_a_yes_to_the_offer(monkeypatch):
    """The extractor has dated a correct "Monday at 10" a week out before; a
    yes that names the offered weekday and time joins the offered showing."""
    text = "Monday 10am works for us"
    now = datetime(2026, 12, 5, 10, 44, tzinfo=AZ)
    msgs = [{"id": "m-yes", "from": "renter", "text": text, "at": now}]
    cls = _cls("accept_offer", [_cand("2026-12-14", "10:00", raw="Monday 10am")])
    calls = _wire_ng(monkeypatch, now, {text: cls}, msgs,
                     [EV_MON_10, EV_MON_11, EV_THU])
    out = responder.handle_reply("t-tom", _offered_doc("evMON10", MON_10),
                                 msgs, text, "m-yes")
    assert out == "sent"
    assert calls["folded"] == [("evMON10", "Lisa")]
    assert calls["created"] == []
