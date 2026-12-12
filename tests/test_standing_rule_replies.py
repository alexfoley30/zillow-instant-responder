"""The reply path's standing-rule answers: `route_question` and
`handle_negotiation`.

Both were untested. `facts.standing_rule_for` has its own regression suite
(test_facts_router) and the templates are checked for tone elsewhere, but
nothing covered the WIRE between them - the eight-branch ladder in
route_question that decides which of those bodies an existing renter is
emailed. A crossed branch there emails a renter a confidently wrong answer
(the floor-plan reply to a pricing question), and no test would have noticed.

Also locked down here:
  * the no-rule path, where the rule is Alex's (8/5, "follow-up slop"): an
    unknown question gets NOTHING sent and one escalation, never an ack.
  * handle_negotiation's ONE ACK EVER guard, which is a Firestore write - and
    the fact that a blocked send must NOT burn it.
  * the two rules route_question has no branch for (see the last section).

Every test drives the real responder functions and the real facts/templates;
only Gmail, Firestore, the calendar API and the LLM are replaced (the harness
from test_book_renter_windows).
"""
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
import templates as T  # noqa: E402
from test_book_renter_windows import _cls, _wire  # noqa: E402

AZ = rules.AZ_TZ
ADDR = "1018 E Marigold Ln, Tempe, AZ, 85281"
RELAY = "relay@convo.zillow.com"
WED_3PM = datetime(2026, 11, 11, 15, 0, tzinfo=AZ)
NAME = "Dana"
MID = "m-q"


def _wire_q(monkeypatch, thread_doc=None):
    calls = _wire(monkeypatch, WED_3PM, {}, msgs=[])
    calls.update(labels=[], sent=[], nh_kw=[])
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda t, s, m: calls["sent"].append((s, m)) or "acquired")
    monkeypatch.setattr(responder.gm, "modify_labels",
                        lambda t, add, rem: calls["labels"].append((add, rem)))
    monkeypatch.setattr(responder, "needs_human",
                        lambda *a, **k: calls["nh"].append(a)
                        or calls["nh_kw"].append(k))
    monkeypatch.setattr(responder.ledger, "get_thread",
                        lambda t: dict(thread_doc or {}))
    return calls


def _ask(calls_question):
    return responder.route_question("t-dana", NAME, ADDR, RELAY,
                                    calls_question, MID)


# ------------------------------------------- each rule sends its OWN answer
# The question texts are the real shapes renters send; the expected body is
# the production template, so a rewired branch fails here rather than live.

ROUTES = [
    ("Do you have a floor plan you could send over?",
     "floor_plan", T.floor_plan_reply(NAME)),
    ("Could you install a fence in the backyard before we move in?",
     "as_is", T.as_is_reply(NAME)),
    ("Does it come with a washer and dryer?",
     "appliances", T.fact_answer(NAME, facts.APPLIANCES_LINE)),
    ("What are the income requirements to get approved?",
     "requirements", T.fact_answer(NAME, facts.REQUIREMENTS_LINE)),
    ("Any chance you could do a virtual tour over FaceTime?",
     "virtual_tour", T.fact_answer(NAME, facts.VIRTUAL_TOUR_LINE)),
    ("Is this a safe area to live?",
     "fair_housing", T.fair_housing_steer(NAME)),
    ("When is the earliest move in date?",
     "move_in_now", T.fact_answer(NAME, facts.MOVE_IN_NOW_LINE)),
]


@pytest.mark.parametrize("question,rule,expected", ROUTES)
def test_each_standing_rule_sends_its_own_body(monkeypatch, question, rule, expected):
    calls = _wire_q(monkeypatch)
    assert facts.standing_rule_for(question) == rule   # the router still agrees

    out = _ask(question)

    assert out == "sent"
    assert calls["replies"] == [expected]
    # One email, under the message's own send lock, tagged for the audit.
    stage, meta = calls["sent"][0]
    assert stage == f"reply__{MID}"
    assert meta["template"] == f"standing:{rule}"
    assert calls["nh"] == []                   # answered, so nobody is pinged


def test_the_answers_are_all_different_bodies(monkeypatch):
    """A crossed branch is only visible if the bodies are distinguishable;
    assert they are, so the table above cannot pass by coincidence."""
    bodies = [expected for _, _, expected in ROUTES]
    assert len(set(bodies)) == len(bodies)


def test_an_answered_question_moves_the_thread_off_needs_reply(monkeypatch):
    calls = _wire_q(monkeypatch)

    _ask("Does it come with a washer and dryer?")

    assert calls["labels"] == [([responder.AWAITING_LABEL],
                                [responder.NEEDS_REPLY_LABEL])]


# ------------------------------- a pricing question is the negotiation reply

def test_a_pricing_question_gets_the_apply_first_reply(monkeypatch):
    calls = _wire_q(monkeypatch)
    q = "Would the owner be willing to come down on the price at all?"
    assert facts.standing_rule_for(q) == "apply_first"

    out = _ask(q)

    assert out == "sent"
    assert calls["replies"] == [T.apply_first(NAME)]
    # Routed through handle_negotiation, so it takes the one-ack-ever lock,
    # not the per-message one: a second price email must stay silent.
    stage, meta = calls["sent"][0]
    assert stage == "negotiation_ack"
    assert meta["template"] == "apply_first"
    assert {"negotiation_acked": True} in calls["upserts"]


# --------------------------------------------- no standing rule: say nothing

NO_RULE = [
    "Is there a HOA and does it cover the front yard landscaping?",
    "How many parking spots does the driveway hold?",
]


@pytest.mark.parametrize("question", NO_RULE)
def test_an_unknown_question_is_escalated_and_never_acked(monkeypatch, question):
    """Alex 8/5: the old "Great question! let me check" ack cost the renter
    two emails for every unknown question. Nothing goes out; a human answers
    once and that one real answer is the whole thread."""
    calls = _wire_q(monkeypatch)
    assert facts.standing_rule_for(question) is None

    out = _ask(question)

    assert out == "no-send:escalated"
    assert calls["replies"] == []
    assert calls["sent"] == []                  # the send lock is never taken
    # The thread is flagged for a human reply and Alex gets the question.
    assert calls["labels"] == [([responder.NEEDS_REPLY_LABEL], [])]
    assert calls["nh"] == [("t-dana", NAME, ADDR, question)]


def test_a_label_failure_still_escalates_the_unknown_question(monkeypatch):
    calls = _wire_q(monkeypatch)

    def boom(thread_id, add, remove):
        raise RuntimeError("Gmail 500")

    monkeypatch.setattr(responder.gm, "modify_labels", boom)

    out = _ask(NO_RULE[0])

    assert out == "no-send:escalated"
    assert calls["nh"], "a label outage must not drop the question"


# ------------------------------------------------ handle_negotiation: one ack

def test_the_first_price_message_is_acked_and_the_ack_is_recorded(monkeypatch):
    calls = _wire_q(monkeypatch)

    out = responder.handle_negotiation("t-dana", NAME, RELAY, MID)

    assert out == "sent"
    assert calls["replies"] == [T.apply_first(NAME)]
    assert {"negotiation_acked": True} in calls["upserts"]


def test_a_second_price_message_is_silent(monkeypatch):
    """Alex: ONE ACK EVER, never "pass it to the owner". Without the guard
    every round of haggling costs the renter another identical email."""
    calls = _wire_q(monkeypatch, thread_doc={"negotiation_acked": True})

    out = responder.handle_negotiation("t-dana", NAME, RELAY, MID)

    assert out == "skipped:one-ack-ever"
    assert calls["replies"] == []
    assert calls["sent"] == []
    assert calls["upserts"] == []


def test_a_blocked_ack_does_not_burn_the_one_ack(monkeypatch):
    """The renter never saw it, so the flag must stay clear - otherwise a
    single review block silences the apply-first reply on that thread for
    good."""
    calls = _wire_q(monkeypatch)
    monkeypatch.setattr(responder, "review_gate",
                        lambda t, body, template, msgs=None: (False, "tone"))

    out = responder.handle_negotiation("t-dana", NAME, RELAY, MID)

    assert out == "no-send:review-blocked"
    assert calls["replies"] == []
    assert {"negotiation_acked": True} not in calls["upserts"]


# ------------------- the two rules the reply path has no branch for (finding)

@pytest.mark.parametrize("question,rule", [
    ("Would you allow me to sublease the home on Airbnb?",
     "no_business_sublease"),
    ("Can you send me an application?", "application_request"),
])
def test_two_rules_with_a_stock_answer_are_escalated_not_answered(monkeypatch,
                                                                  question,
                                                                  rule):
    """Characterising today's behaviour, not endorsing it.

    facts.ANSWER_LINES carries a stock answer for all ten standing rules and
    the FIRST reply merges it inline. route_question - the path for a renter
    already on a thread - only has branches for eight of them, so these two
    fall through to "send nothing, escalate" even though the brokerage answer
    is sitting right there. For no_business_sublease that is the blanket
    decline Alex set 2026-08-18; for application_request it is the opposite of
    the rule shipped for first replies in #179 ("application requests get the
    link and a tour ask, not a question ack + ping").

    Flagged in the PR body. If the branches are added, this test should flip
    to asserting the body that goes out.
    """
    calls = _wire_q(monkeypatch)
    assert facts.standing_rule_for(question) == rule
    assert facts.ANSWER_LINES.get(rule), "a stock answer exists for this rule"

    out = _ask(question)

    assert out == "no-send:escalated"
    assert calls["replies"] == []
    assert calls["nh"] == [("t-dana", NAME, ADDR, question)]
