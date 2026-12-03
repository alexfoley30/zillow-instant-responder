"""The send lock and the pre-send review, now owned by one helper each.

send_stage, book_accepted_offer and both halves of _book_valid_slot used to
carry four hand-copied versions of the same reserve -> Gmail-check -> takeover
dance, and four copies of the mark-failed + escalate that follows a review
block. These tests pin the contract of the single version so the copies can
never grow back unnoticed: "" means the caller may send, anything else is the
caller's own return string and means no send.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DRY_RUN", "true")

import responder  # noqa: E402


# ---------------------------------------------------------------- _claim_send

def test_acquired_lock_lets_the_caller_send(monkeypatch):
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda t, s, m: "acquired")
    assert responder._claim_send("t1", "first_reply", {}) == ""


def test_already_sent_and_in_flight_both_skip(monkeypatch):
    for verdict in ("already-sent", "in-flight"):
        monkeypatch.setattr(responder.ledger, "reserve_send",
                            lambda t, s, m, v=verdict: v)
        assert responder._claim_send("t1", "first_reply", {}) == \
            f"skipped:{verdict}"


def test_recover_backfills_when_alex_already_replied(monkeypatch):
    marked = []
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda t, s, m: "recover")
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda t: ["m"])
    monkeypatch.setattr(responder.gm, "alex_replied_after", lambda msgs, mid: True)
    monkeypatch.setattr(responder.ledger, "mark_sent",
                        lambda t, s, **f: marked.append((t, s, f)))
    # send_stage reports the backfill with its own outcome string; the book
    # paths take the default. Both must still be a no-send.
    assert responder._claim_send(
        "t1", "first_reply", {}, "msg1",
        recovered_result="skipped:recovered-already-sent") == \
        "skipped:recovered-already-sent"
    assert responder._claim_send("t1", "booked__ev1", {}, "msg1") == \
        "skipped:recovered"
    assert [m[2]["recovered"] for m in marked] == \
        ["backfilled-from-gmail", "backfilled-from-gmail"]


def test_recover_takes_over_a_stale_doc(monkeypatch):
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda t, s, m: "recover")
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda t: [])
    monkeypatch.setattr(responder.gm, "alex_replied_after", lambda msgs, mid: False)
    monkeypatch.setattr(responder.ledger, "takeover_send", lambda t, s: True)
    assert responder._claim_send("t1", "first_reply", {}, "msg1") == ""


def test_lost_takeover_never_sends(monkeypatch):
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda t, s, m: "recover")
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda t: [])
    monkeypatch.setattr(responder.gm, "alex_replied_after", lambda msgs, mid: False)
    monkeypatch.setattr(responder.ledger, "takeover_send", lambda t, s: False)
    assert responder._claim_send("t1", "first_reply", {}, "msg1") == \
        "skipped:takeover-lost"


# ------------------------------------------------------------ _review_or_fail

def test_review_pass_lets_the_caller_send(monkeypatch):
    monkeypatch.setattr(responder, "review_gate", lambda t, b, k: (True, ""))
    assert responder._review_or_fail("t1", "first_reply", "body",
                                     "availability_ask") == ""


def test_review_block_marks_failed_and_escalates(monkeypatch):
    failed, escalated = [], []
    monkeypatch.setattr(responder, "review_gate",
                        lambda t, b, k: (False, "contradicts the renter"))
    monkeypatch.setattr(responder.ledger, "mark_failed",
                        lambda t, s, e: failed.append((t, s, e)))
    monkeypatch.setattr(responder, "_escalate_review_block",
                        lambda t, r, k: escalated.append((t, r, k)))
    out = responder._review_or_fail("t1", "booked__ev1", "body", "booking_new")
    assert out == "no-send:review-blocked"
    assert failed == [("t1", "booked__ev1",
                       "review-blocked: contradicts the renter")]
    assert escalated == [("t1", "contradicts the renter", "booking_new")]
