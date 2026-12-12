"""The send lock and the review gate, once each instead of four times.

send_stage, book_accepted_offer and both halves of _book_valid_slot each
carried their own copy of the reserve -> Gmail-check -> takeover block and of
the review-gate block. Every test in the suite stubs reserve_send to
"acquired", so the recover branch - the one that decides whether a renter
gets a second copy of an email - had no coverage in any of the four. These
tests pin _claim_send and _review_or_fail, including the per-caller
`recovered` tag and skip string that the copies had drifted on.
"""
from datetime import datetime

import llm
import responder
from rules import AZ_TZ

_NOW = datetime(2026, 12, 12, 9, 0, tzinfo=AZ_TZ)


# ------------------------------------------------------------ _claim_send

def test_acquired_lock_lets_the_caller_through(monkeypatch):
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda *a, **k: "acquired")
    assert responder._claim_send("t1", "first_reply", {}, "m1") is None


def test_already_sent_and_in_flight_skip(monkeypatch):
    for verdict in ("already-sent", "in-flight"):
        monkeypatch.setattr(responder.ledger, "reserve_send",
                            lambda *a, **k: verdict)
        assert responder._claim_send("t1", "first_reply", {}, "m1") == \
            f"skipped:{verdict}"


def test_recover_backfills_when_alex_already_replied(monkeypatch):
    """The send already went out: record it, never send a second copy."""
    sent = []
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda *a, **k: "recover")
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda tid: [{}])
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda msgs, mid: True)
    monkeypatch.setattr(responder.ledger, "mark_sent",
                        lambda tid, stage, **kw: sent.append(kw))
    out = responder._claim_send("t1", "first_reply", {}, "m1",
                                recovered_tag="backfilled-from-gmail",
                                recovered_result="skipped:recovered-already-sent")
    assert out == "skipped:recovered-already-sent"
    assert sent == [{"recovered": "backfilled-from-gmail"}]


def test_recover_defaults_match_the_booking_callers(monkeypatch):
    sent = []
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda *a, **k: "recover")
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda tid: [{}])
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda msgs, mid: True)
    monkeypatch.setattr(responder.ledger, "mark_sent",
                        lambda tid, stage, **kw: sent.append(kw))
    assert responder._claim_send("t1", "booked__e1", {}, "m1") == \
        "skipped:recovered"
    assert sent == [{"recovered": "backfilled"}]


def test_recover_takes_over_a_stale_doc(monkeypatch):
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda *a, **k: "recover")
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda tid: [{}])
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda msgs, mid: False)
    monkeypatch.setattr(responder.ledger, "takeover_send",
                        lambda tid, stage: True)
    assert responder._claim_send("t1", "first_reply", {}, "m1") is None


def test_lost_takeover_never_sends(monkeypatch):
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda *a, **k: "recover")
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda tid: [{}])
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda msgs, mid: False)
    monkeypatch.setattr(responder.ledger, "takeover_send",
                        lambda tid, stage: False)
    assert responder._claim_send("t1", "first_reply", {}, "m1") == \
        "skipped:takeover-lost"


# -------------------------------------------------------- _review_or_fail

def test_review_pass_lets_the_send_through(monkeypatch):
    monkeypatch.setattr(responder, "review_gate", lambda *a, **k: (True, ""))
    assert responder._review_or_fail("t1", "first_reply", "body",
                                     "availability_ask") is None


def test_review_block_records_escalates_and_stops(monkeypatch):
    failed, escalated = [], []
    monkeypatch.setattr(responder, "review_gate",
                        lambda *a, **k: (False, "contradicts the renter"))
    monkeypatch.setattr(responder.ledger, "mark_failed",
                        lambda tid, stage, err: failed.append((stage, err)))
    monkeypatch.setattr(responder, "_escalate_review_block",
                        lambda tid, why, tpl: escalated.append((why, tpl)))
    out = responder._review_or_fail("t1", "booked__e1", "body", "booking_new")
    assert out == "no-send:review-blocked"
    assert failed == [("booked__e1", "review-blocked: contradicts the renter")]
    assert escalated == [("contradicts the renter", "booking_new")]


# ----------------------------------------------------------- _haiku_json

def test_haiku_json_without_a_key_is_none(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert llm._haiku_json("prompt", llm.SCHEMA, 256) is None


def test_classify_falls_back_to_regex_when_the_call_raises(monkeypatch):
    monkeypatch.setattr(llm, "_haiku_json",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("503")))
    assert llm._api_call("tomorrow at 2pm", "", _NOW) is None


def test_review_without_a_key_fails_open_as_unavailable(monkeypatch):
    monkeypatch.setattr(llm, "_haiku_json", lambda *a, **k: None)
    assert llm.review_reply("convo", "body", "booking_new") == \
        {"verdict": "send", "reason": "review-unavailable"}


def test_review_error_fails_open_separately(monkeypatch):
    monkeypatch.setattr(llm, "_haiku_json",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("503")))
    assert llm.review_reply("convo", "body", "booking_new") == \
        {"verdict": "send", "reason": "review-error"}


def test_review_malformed_verdict_fails_open(monkeypatch):
    monkeypatch.setattr(llm, "_haiku_json",
                        lambda *a, **k: {"verdict": "maybe", "reason": "?"})
    assert llm.review_reply("convo", "body", "booking_new") == \
        {"verdict": "send", "reason": "review-malformed"}
