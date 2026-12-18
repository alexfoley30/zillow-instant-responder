"""The send lock has ONE implementation (responder._acquire_send).

send_stage and the three booking paths each used to carry their own copy of
the reserve -> recover -> takeover ladder. These pin the behaviour the copies
had, so a future edit to the shared helper cannot quietly change what the
ledger records or what a losing caller returns.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DRY_RUN", "true")

import responder  # noqa: E402


@pytest.fixture
def lock(monkeypatch):
    calls = {"reserved": [], "sent": [], "takeovers": [], "fetches": []}
    monkeypatch.setattr(responder.ledger, "mark_sent",
                        lambda t, s, **f: calls["sent"].append((s, f)))
    monkeypatch.setattr(responder.gm, "fetch_thread",
                        lambda t: calls["fetches"].append(t) or [])
    return calls


def _wire(monkeypatch, verdict, alex_replied=False, takeover=True, calls=None):
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda t, s, m: calls["reserved"].append((s, m)) or verdict)
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda msgs, mid: alex_replied)
    monkeypatch.setattr(responder.ledger, "takeover_send",
                        lambda t, s: calls["takeovers"].append(s) or takeover)


def test_acquired_lets_the_caller_through(monkeypatch, lock):
    _wire(monkeypatch, "acquired", calls=lock)
    assert responder._acquire_send("t1", "first_reply", {}, "m1") is None
    assert lock["reserved"] == [("first_reply", {})]


@pytest.mark.parametrize("verdict", ["already-sent", "in-flight"])
def test_a_lost_lock_stops_the_caller(monkeypatch, lock, verdict):
    _wire(monkeypatch, verdict, calls=lock)
    assert responder._acquire_send("t1", "booked__ev1", {}, "m1") == \
        f"skipped:{verdict}"
    assert lock["sent"] == []


def test_recover_backfills_when_alex_already_replied(monkeypatch, lock):
    _wire(monkeypatch, "recover", alex_replied=True, calls=lock)
    out = responder._acquire_send("t1", "booked__ev1", {}, "m1")
    assert out == "skipped:recovered"
    assert lock["sent"] == [("booked__ev1", {"recovered": "backfilled"})]


def test_send_stage_keeps_its_own_audit_strings(monkeypatch, lock):
    """send_stage recorded 'backfilled-from-gmail' and returned
    'skipped:recovered-already-sent' long before the helper existed."""
    _wire(monkeypatch, "recover", alex_replied=True, calls=lock)
    out = responder._acquire_send(
        "t1", "first_reply", {}, "m1",
        recovered_tag="backfilled-from-gmail",
        recovered_result="skipped:recovered-already-sent")
    assert out == "skipped:recovered-already-sent"
    assert lock["sent"] == [("first_reply",
                             {"recovered": "backfilled-from-gmail"})]


def test_recover_takes_over_a_stale_doc(monkeypatch, lock):
    _wire(monkeypatch, "recover", alex_replied=False, takeover=True, calls=lock)
    assert responder._acquire_send("t1", "nudge", {}, "m1") is None
    assert lock["takeovers"] == ["nudge"]
    assert lock["sent"] == []


def test_a_lost_takeover_never_sends(monkeypatch, lock):
    _wire(monkeypatch, "recover", alex_replied=False, takeover=False, calls=lock)
    assert responder._acquire_send("t1", "nudge", {}, "m1") == \
        "skipped:takeover-lost"


def test_review_block_marks_failed_and_escalates(monkeypatch):
    seen = {}
    monkeypatch.setattr(responder, "review_gate",
                        lambda t, b, k: (False, "contradicts the renter"))
    monkeypatch.setattr(responder.ledger, "mark_failed",
                        lambda t, s, e: seen.update(failed=(s, e)))
    monkeypatch.setattr(responder, "_escalate_review_block",
                        lambda t, why, tmpl: seen.update(escalated=(why, tmpl)))
    assert responder._review_or_escalate("t1", "booked__ev1", "body",
                                         "booking_new") is False
    assert seen["failed"] == ("booked__ev1",
                              "review-blocked: contradicts the renter")
    assert seen["escalated"] == ("contradicts the renter", "booking_new")


def test_review_pass_records_nothing(monkeypatch):
    monkeypatch.setattr(responder, "review_gate", lambda t, b, k: (True, ""))
    monkeypatch.setattr(responder.ledger, "mark_failed",
                        lambda *a, **k: pytest.fail("cleared send marked failed"))
    assert responder._review_or_escalate("t1", "s", "body", "booking_new") is True
