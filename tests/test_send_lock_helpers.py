"""The send lock and the label fallback live in ONE place now.

Four sending paths (send_stage, book_accepted_offer, and both halves of
_book_valid_slot) each carried their own copy of the reserve -> recover ->
Gmail-check -> takeover dance and of the "apply labels, else park them for
cron" block. These tests pin the shared helpers' contract so the copies
cannot quietly come back.
"""
import ledger
import gmail_client as gm
import responder


def _spy(monkeypatch, verdict, takeover=True, alex_replied=False):
    calls = {"marked": [], "takeover": []}
    monkeypatch.setattr(ledger, "reserve_send",
                        lambda t, s, m: verdict)
    monkeypatch.setattr(ledger, "mark_sent",
                        lambda t, s, **kw: calls["marked"].append((t, s, kw)))
    monkeypatch.setattr(ledger, "takeover_send",
                        lambda t, s: calls["takeover"].append((t, s)) or takeover)
    monkeypatch.setattr(gm, "fetch_thread", lambda t: [{"id": "m1"}])
    monkeypatch.setattr(gm, "alex_replied_after", lambda msgs, mid: alex_replied)
    return calls


def test_acquired_lock_lets_the_caller_proceed(monkeypatch):
    _spy(monkeypatch, "acquired")
    assert responder._claim_stage("t1", "first_reply", {}) is None


def test_already_sent_and_in_flight_skip(monkeypatch):
    _spy(monkeypatch, "already-sent")
    assert responder._claim_stage("t1", "s", {}) == "skipped:already-sent"
    _spy(monkeypatch, "in-flight")
    assert responder._claim_stage("t1", "s", {}) == "skipped:in-flight"


def test_recover_backfills_when_gmail_shows_alex_already_replied(monkeypatch):
    calls = _spy(monkeypatch, "recover", alex_replied=True)
    assert responder._claim_stage("t1", "s", {}, "msg1") == "skipped:recovered"
    assert calls["marked"] == [("t1", "s", {"recovered": "backfilled"})]
    assert calls["takeover"] == []


def test_recover_markers_stay_per_caller(monkeypatch):
    """send_stage's own recovery strings differ from the booking paths'; the
    helper keeps them as parameters rather than flattening the audit trail."""
    calls = _spy(monkeypatch, "recover", alex_replied=True)
    out = responder._claim_stage(
        "t1", "s", {}, "msg1", recovered="backfilled-from-gmail",
        recovered_result="skipped:recovered-already-sent")
    assert out == "skipped:recovered-already-sent"
    assert calls["marked"][0][2] == {"recovered": "backfilled-from-gmail"}


def test_recover_takes_over_a_stale_reservation(monkeypatch):
    calls = _spy(monkeypatch, "recover")
    assert responder._claim_stage("t1", "s", {}, "msg1") is None
    assert calls["takeover"] == [("t1", "s")]


def test_lost_takeover_never_sends(monkeypatch):
    _spy(monkeypatch, "recover", takeover=False)
    assert responder._claim_stage("t1", "s", {}, "msg1") == "skipped:takeover-lost"


def test_label_failure_is_parked_not_raised(monkeypatch):
    parked = []

    def _boom(thread_id, add, remove):
        raise RuntimeError("composio 503")

    monkeypatch.setattr(gm, "modify_labels", _boom)
    monkeypatch.setattr(ledger, "set_labels_pending",
                        lambda t, s, a, r: parked.append((t, s, a, r)))
    responder._apply_labels("t1", "booked__e1", ["L_handled"], ["L_await"],
                            "booking")
    assert parked == [("t1", "booked__e1", ["L_handled"], ["L_await"])]


def test_no_labels_means_no_call(monkeypatch):
    called = []
    monkeypatch.setattr(gm, "modify_labels",
                        lambda t, a, r: called.append((a, r)))
    responder._apply_labels("t1", "nudge", [], [], "nudge")
    assert called == []
