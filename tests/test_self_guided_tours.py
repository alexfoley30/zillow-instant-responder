"""Alex 2026-12-31: "update the Zillow responder to make sure that we reply that
we don't do self-guided tours."

Melissa (29528 N Little Leaf, 12/31) asked "any self guided tours available?"
and got "Great question! I'm checking on that for you" plus a ping to Alex.
The phrases below are how real renters asked it in 2024-2026. Every flow test
drives the real responder (the harness from test_book_renter_windows)."""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import pytest  # noqa: E402

import facts  # noqa: E402
import responder  # noqa: E402
import rules  # noqa: E402
from test_book_renter_windows import _cand, _cls, _wire  # noqa: E402

AZ = rules.AZ_TZ
ADDR = "29528 N Little Leaf Dr, San Tan Valley, AZ, 85143"
RELAY = "relay@convo.zillow.com"
WED_3PM = datetime(2026, 11, 11, 15, 0, tzinfo=AZ)
LINE = facts.SELF_TOUR_LINE


def _doc(**kw):
    return {"renter_name": "Sam", "property_address": ADDR,
            "relay_email": RELAY, "state": "AWAITING_TIME", **kw}


def _reply(text, doc=None, msgs=()):
    return responder.handle_reply("t-s", doc or _doc(), list(msgs), text, "m-s")


# ---------------------------------------------------------------- wording

@pytest.mark.parametrize("text", [
    "Hello, any self guided tours available?",
    "Are the tours self guided?",
    "I would like to schedule a self-guided tour.",
    "12/12/26 around 1:15pm. Self Guided Preferred",
    "Will you be meeting me there or will it be self guided?",
    "Would it be a self tour?", "Is there no self tour option?",
    "I'm trying to see if a self tour is available",
    "do you do self showings", "Is there a self\u2011guided option?",
    "selfguided?", "Can we tour it on our own?",
    "Could I see the house without an agent?"])
def test_real_ways_renters_ask(text):
    assert facts.split_self_tour(text)[0]


@pytest.mark.parametrize("text", [
    "I'm self employed, is that ok?", "Can I tour it Saturday at 2?",
    "Could we do a virtual tour instead?",
    "I want to see if I can afford to live on my own",
    "I'll be touring by myself", "Is there a lockbox? I'm at the door",
    "What's the gate code?", ""])
def test_not_a_self_tour_ask(text):
    assert facts.split_self_tour(text) == (False, text)


def test_other_questions_survive():
    assert facts.split_self_tour(
        "Are tours self guided? Does it have a garage?")[1] == \
        "Does it have a garage?"
    assert facts.split_self_tour(
        "Is it self guided and what is the pet policy?")[1] == \
        "what is the pet policy?"
    assert facts.split_self_tour(
        "Is there a garage and are tours self guided?")[1] == \
        "Is there a garage?"


# ------------------------------------------------------------ first message

def _first(text):
    return responder.handle_new_inquiry("t-n", "Sam", ADDR, RELAY, text, "m-n")


@pytest.mark.parametrize("text", [
    "Hello, any self guided tours available?",
    "I would like to schedule a self-guided tour."])
def test_first_message_is_answered_with_no_ping(monkeypatch, text):
    calls = _wire(monkeypatch, WED_3PM, {})
    assert _first(text) == "sent"
    body, = calls["replies"]
    assert body.count(LINE) == 1
    assert "Great question" not in body
    assert "what day and time works" in body
    assert calls["nh"] == []


def test_first_message_with_a_time_books_it_and_answers(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"1:15": _cls("propose_time", [
        _cand("2026-11-14", "13:15", raw="11/14 around 1:15pm")])})
    assert _first("I would like to schedule a tour. 11/14/26 around 1:15pm. "
                  "Self Guided Preferred") == "sent"
    body, = calls["replies"]
    assert "You're all set!" in body and body.count(LINE) == 1
    assert len(calls["created"]) == 1


def test_first_message_known_other_question_gets_both_answers(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {})
    _first("Are tours self guided? Does it come with a washer and dryer?")
    body, = calls["replies"]
    assert LINE in body and facts.APPLIANCES_LINE in body
    assert calls["nh"] == []


def test_first_message_unknown_other_question_still_reaches_alex(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {})
    _first("Are tours self guided? Does it have a three car garage?")
    body, = calls["replies"]
    assert LINE in body and "Great question" in body
    assert len(calls["nh"]) == 1


# ------------------------------------------------------------ later replies

def test_question_on_an_open_thread_asks_for_a_time(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls("question", [],
                                                      "Is it self guided?")})
    assert _reply("Is it self guided tour?") == "sent"
    body, = calls["replies"]
    assert body.count(LINE) == 1 and "What day and time works" in body
    assert calls["nh"] == []


def test_question_on_a_booked_thread_does_not_ask_for_a_time(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls("question", [], "x")})
    _reply("Will it be a self guided tour?", _doc(state="BOOKED"))
    body, = calls["replies"]
    assert LINE in body and "What day and time" not in body


def test_question_about_a_live_offer_does_not_ask_for_a_time(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls("question", [], "x")})
    monkeypatch.setattr(responder, "_offer_is_live", lambda d, n: True)
    _reply("Is that one self guided?", _doc(state="OFFERED"))
    body, = calls["replies"]
    assert LINE in body and "What day and time" not in body


def test_time_plus_question_books_and_answers(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"5pm": _cls("propose_time", [
        _cand("2026-11-13", "14:00", raw="Friday 2pm")])})
    assert _reply("I can be there Friday, not 5pm but 2! Will you be meeting "
                  "me there or will it be self guided?") == "sent"
    body, = calls["replies"]
    assert "You're all set!" in body and body.count(LINE) == 1


def test_yes_to_an_existing_showing_books_and_answers(monkeypatch):
    start = datetime(2026, 11, 14, 11, 0, tzinfo=AZ)
    calls = _wire(monkeypatch, WED_3PM, {"do that": _cls("accept_offer", [])})
    monkeypatch.setattr(responder.cal, "find_existing_showings",
                        lambda *a, **k: [{"event": {"id": "ev1"},
                                          "start_az": start,
                                          "when_human": "Saturday 11:00 AM"}])
    monkeypatch.setattr(responder.cal, "fold_renter_into_event",
                        lambda e, n: None)
    monkeypatch.setattr(responder.cal, "agent_name_from_event",
                        lambda e: "Alex Foley")
    doc = _doc(state="OFFERED", offered_event_id="ev1",
               offered_start_iso=start.isoformat(),
               last_reply_template="offer_existing")
    assert _reply("Yeah I can do that. Will it be a self guided tour?",
                  doc) == "sent"
    body, = calls["replies"]
    assert "You're all set!" in body and body.count(LINE) == 1


def test_vague_time_gets_the_answer_on_top(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls("vague_time", [])})
    monkeypatch.setattr(responder.cal, "find_existing_showings",
                        lambda *a, **k: [])
    assert _reply("Can I schedule a self guided tour ?") == "sent"
    body, = calls["replies"]
    assert body.count(LINE) == 1 and "What exact day and time" in body


@pytest.mark.parametrize("intent", ["benign_closer", "other"])
def test_asks_that_used_to_send_nothing_are_answered(monkeypatch, intent):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls(intent, [])})
    assert _reply("Great, see you then. I assume it's self guided",
                  _doc(state="BOOKED")) == "sent"
    body, = calls["replies"]
    assert LINE in body


def test_unknown_second_question_is_answered_and_escalated(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls("question", [], "x")})
    _reply("Is it self guided? Does it have a three car garage?")
    assert LINE in calls["replies"][0]
    assert [a[3] for a in calls["nh"]] == ["Does it have a three car garage?"]


def test_said_once_then_pushback_goes_to_alex(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls("question", [], "So no "
                                                      "self tour at all?")})
    monkeypatch.setattr(responder.gm, "is_from_alex", lambda m: m["alex"])
    said = {"alex": True, "text": "Hi Sam,\n\n" + LINE.replace(" happy", "\nhappy")}
    out = _reply("So no self tour at all?", msgs=[said])
    assert out == "no-send:escalated"
    assert calls["replies"] == [] and len(calls["nh"]) == 1


def test_leased_home_is_never_invited_back(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls("question", [], "x")})
    monkeypatch.setattr(responder.rules, "is_blocked_address", lambda a, b: True)
    assert _reply("Is it self guided?") == "no-send:blocked-address"
    assert calls["replies"] == [] and len(calls["nh"]) == 1


def test_answer_does_not_leak_into_the_next_renter(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {
        "self": _cls("question", [], "x"), "weekend": _cls("vague_time", [])})
    monkeypatch.setattr(responder.cal, "find_existing_showings",
                        lambda *a, **k: [])
    _reply("Is it self guided?")
    _reply("Sometime this weekend")
    assert LINE in calls["replies"][0] and LINE not in calls["replies"][1]


def test_time_read_as_a_question_still_books(monkeypatch):
    calls = _wire(monkeypatch, WED_3PM, {"self": _cls("question", [
        _cand("2026-11-13", "14:00", raw="Friday at 2")], "Is it self guided?")})
    assert _reply("Could I come Friday at 2? Is it self guided?") == "sent"
    body, = calls["replies"]
    assert "You're all set!" in body and body.count(LINE) == 1
