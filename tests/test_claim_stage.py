"""The send lock, now that it is written once instead of four times.

"No lock, no send. Ever." used to be four hand-copied blocks: send_stage, the
fold in book_accepted_offer, the adjacency snap and the new-event booking in
_book_valid_slot. They had already drifted on what they record for a recovery,
and a fifth send path would have been a fifth copy. responder.claim_stage is
the single sequence; these tests pin every verdict it can return, so all four
callers are covered at once.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DRY_RUN", "true")

import responder  # noqa: E402


def _wire(monkeypatch, verdict, alex_replied=False, takeover=True):
    calls = {"reserved": [], "sent": [], "fetched": [], "takeovers": []}
    led = responder.ledger
    monkeypatch.setattr(led, "reserve_send",
                        lambda t, s, m: calls["reserved"].append((t, s, m))
                        or verdict)
    monkeypatch.setattr(led, "mark_sent",
                        lambda t, s, **f: calls["sent"].append((t, s, f)))
    monkeypatch.setattr(led, "takeover_send",
                        lambda t, s: calls["takeovers"].append(s) or takeover)
    monkeypatch.setattr(responder.gm, "fetch_thread",
                        lambda t: calls["fetched"].append(t) or [])
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda m, mid: alex_replied)
    return calls


def _claim(**kw):
    return responder.claim_stage(
        "t1", "first_reply", {"template": "availability_ask"}, "m1",
        recovered_result=kw.pop("recovered_result", "skipped:recovered"),
        recovered_marker=kw.pop("recovered_marker", "backfilled"), **kw)


def test_acquired_means_the_caller_owns_the_lock_and_goes_on(monkeypatch):
    calls = _wire(monkeypatch, "acquired")
    assert _claim() is None            # None = proceed to send
    assert calls["fetched"] == []      # no Gmail read on the happy path
    assert calls["takeovers"] == []


def test_already_sent_and_in_flight_stop_the_send(monkeypatch):
    for verdict in ("already-sent", "in-flight"):
        calls = _wire(monkeypatch, verdict)
        assert _claim() == f"skipped:{verdict}"
        assert calls["fetched"] == []


def test_recover_backfills_when_gmail_shows_alex_already_replied(monkeypatch):
    """Ambiguity resolves against the source of truth: the thread itself."""
    calls = _wire(monkeypatch, "recover", alex_replied=True)
    assert _claim() == "skipped:recovered"
    assert calls["fetched"] == ["t1"]
    assert calls["sent"] == [("t1", "first_reply", {"recovered": "backfilled"})]
    assert calls["takeovers"] == []    # nothing to take over, it went out


def test_recover_takes_the_lock_over_when_nothing_was_sent(monkeypatch):
    calls = _wire(monkeypatch, "recover", alex_replied=False, takeover=True)
    assert _claim() is None            # ours now: proceed
    assert calls["takeovers"] == ["first_reply"]
    assert calls["sent"] == []


def test_recover_losing_the_takeover_race_never_sends(monkeypatch):
    _wire(monkeypatch, "recover", alex_replied=False, takeover=False)
    assert _claim() == "skipped:takeover-lost"


def test_each_caller_keeps_its_own_recovery_wording(monkeypatch):
    """send_stage and the three booking paths record recoveries under
    different names; the audit trail in zillow_sends must read as it did."""
    calls = _wire(monkeypatch, "recover", alex_replied=True)
    assert _claim(recovered_result="skipped:recovered-already-sent",
                  recovered_marker="backfilled-from-gmail") == \
        "skipped:recovered-already-sent"
    assert calls["sent"][0][2] == {"recovered": "backfilled-from-gmail"}


def test_the_meta_reaches_the_ledger_unchanged(monkeypatch):
    calls = _wire(monkeypatch, "acquired")
    _claim()
    assert calls["reserved"] == [("t1", "first_reply",
                                  {"template": "availability_ask"})]


# ------------------------------------------------------------ review + labels

def test_review_or_fail_marks_failed_and_escalates_once(monkeypatch):
    failed, escalated = [], []
    monkeypatch.setattr(responder, "review_gate",
                        lambda t, b, tpl: (False, "contradicts the renter"))
    monkeypatch.setattr(responder.ledger, "mark_failed",
                        lambda t, s, e: failed.append((t, s, e)))
    monkeypatch.setattr(responder, "_escalate_review_block",
                        lambda t, r, tpl: escalated.append((t, r, tpl)))
    assert responder.review_or_fail("t1", "st", "body", "booking_new") == \
        "no-send:review-blocked"
    assert failed == [("t1", "st", "review-blocked: contradicts the renter")]
    assert escalated == [("t1", "contradicts the renter", "booking_new")]


def test_review_or_fail_passes_quietly(monkeypatch):
    monkeypatch.setattr(responder, "review_gate", lambda t, b, tpl: (True, ""))
    assert responder.review_or_fail("t1", "st", "body", "booking_new") is None


def test_a_label_failure_queues_for_retry_and_never_resends(monkeypatch):
    pending = []

    def boom(*a, **k):
        raise RuntimeError("gmail 503")

    monkeypatch.setattr(responder.gm, "modify_labels", boom)
    monkeypatch.setattr(responder.ledger, "set_labels_pending",
                        lambda t, s, a, r: pending.append((t, s, a, r)))
    responder.apply_labels("t1", "st", ["L_handled"], ["L_awaiting"], "after fold")
    assert pending == [("t1", "st", ["L_handled"], ["L_awaiting"])]


def test_no_labels_means_no_gmail_call(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("modify_labels must not be called with no labels")

    monkeypatch.setattr(responder.gm, "modify_labels", boom)
    responder.apply_labels("t1", "st", [], [], "nudge")
