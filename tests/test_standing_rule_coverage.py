"""Every standing rule answers on BOTH paths, or neither.

2026-12-21: the rule -> answer mapping was written twice. facts.ANSWER_LINES
answered a question asked in a FIRST inquiry; an if/elif chain in
responder.route_question answered the same question asked in a REPLY. The
chain had fallen two rules behind facts._RULES, so "can I sublease this?" and
"can you send me the application?" on an existing thread matched a standing
rule, fell off the end of the chain with body=None, and were escalated to Alex
with nothing sent to the renter - while the identical question from a new lead
was answered inline.

These tests lock the two mappings together: anything facts.standing_rule_for
can return must produce a renter-facing body (or be apply_first, which is a
negotiation with its own one-ack-ever state).
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import facts  # noqa: E402
import responder  # noqa: E402
import rules  # noqa: E402
from test_book_renter_windows import _cls, _wire  # noqa: E402


ALL_RULES = [key for key, _rx in facts._RULES]

AZ = rules.AZ_TZ
ADDR = "2701 E Willetta St, Phoenix, AZ, 85008"
RELAY = "relay@convo.zillow.com"
WED_11AM = datetime(2026, 11, 11, 11, 0, tzinfo=AZ)


def test_every_rule_has_an_inline_answer_line():
    """The first-reply path: facts.ANSWER_LINES must cover every rule."""
    missing = [k for k in ALL_RULES if not facts.ANSWER_LINES.get(k)]
    assert missing == [], f"rules with no inline answer line: {missing}"


def test_every_rule_answers_on_the_reply_path():
    """The reply path: question_body must produce a body for every rule.
    apply_first is the one exception - it routes to handle_negotiation."""
    silent = [k for k in ALL_RULES
              if k != "apply_first" and not responder.question_body(k, "Dana")]
    assert silent == [], f"rules that would escalate in silence: {silent}"


def test_the_two_rules_that_had_drifted_off_the_chain():
    for key, needle in (("no_business_sublease", "residential use only"),
                        ("application_request", facts.APP_LINK)):
        body = responder.question_body(key, "Dana")
        assert body, f"{key} must answer on the reply path"
        assert needle in body
        assert body.startswith("Hi Dana,")


def test_bespoke_templates_are_unchanged():
    """The three rules whose reply steers to a tour keep their own copy."""
    assert "floor plans or room measurements" in responder.question_body(
        "floor_plan", "Dana")
    assert "just as you see it" in responder.question_body("as_is", "Dana")
    assert "visiting the neighborhood" in responder.question_body(
        "fair_housing", "Dana")


def test_fact_answer_rules_keep_their_exact_lines():
    """These four used to be spelled out in the chain as fact_answer(X_LINE);
    they must still send byte-identical copy now they come from ANSWER_LINES."""
    for key, line in (("appliances", facts.APPLIANCES_LINE),
                      ("requirements", facts.REQUIREMENTS_LINE),
                      ("virtual_tour", facts.VIRTUAL_TOUR_LINE),
                      ("move_in_now", facts.MOVE_IN_NOW_LINE)):
        assert responder.question_body(key, "Dana") == facts_answer(line)


def facts_answer(line):
    import templates as T
    return T.fact_answer("Dana", line)


def test_no_rule_means_no_body():
    assert responder.question_body(None, "Dana") is None
    assert responder.question_body("apply_first", "Dana") is None


# ------------------------------------------- end to end through handle_reply

def _doc():
    return {"renter_name": "Trever", "property_address": ADDR,
            "relay_email": RELAY, "state": "AWAITING_TIME"}


def _ask(monkeypatch, text):
    """Drive the real reply path with `text` classified as a question."""
    calls = _wire(monkeypatch, WED_11AM,
                  {text[:20]: _cls("question", [], question=text)})
    result = responder.handle_reply("t-sr", _doc(), [], text, "m-sr")
    return result, calls


def test_application_request_on_a_reply_sends_the_link(monkeypatch):
    """Trever, 250 W Queen Creek #102, 2026-11-12. Alex: "why aren't we just
    giving him a link to the application and setting up an appointment"."""
    result, calls = _ask(monkeypatch, "Can you send me an application please?")
    assert result == "sent"
    assert len(calls["replies"]) == 1
    assert facts.APP_LINK in calls["replies"][0]
    assert calls["nh"] == []      # nobody gets paged for a standing answer


def test_sublease_question_on_a_reply_gets_the_brokerage_decline(monkeypatch):
    result, calls = _ask(
        monkeypatch, "Would you allow us to sublease the home on Airbnb?")
    assert result == "sent"
    assert "residential use only" in calls["replies"][0]
    assert calls["nh"] == []


def test_a_question_with_no_standing_rule_still_escalates(monkeypatch):
    """The fallback must not have become "answer everything": an unknown
    property question sends NOTHING and pages Alex, as it always did."""
    result, calls = _ask(
        monkeypatch, "How old is the water heater in the garage?")
    assert result == "no-send:escalated"
    assert calls["replies"] == []
    assert len(calls["nh"]) == 1
