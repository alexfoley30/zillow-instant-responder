"""The send lock and the review gate exist ONCE.

Four paths send renter email (send_stage, the fold confirmation, the
adjacency-snap fold, a new booking) and each used to run the reserve ->
skip -> Gmail-check -> takeover ceremony, and the review-gate bookkeeping
after it, inline. These tests pin the extracted helpers so a fifth send path
cannot quietly reimplement a four-step lock and drop a step.
"""
import responder
from responder import ledger


def _wire(monkeypatch, verdict, alex_replied=False, takeover=True):
    calls = {"sent": [], "taken": []}
    monkeypatch.setattr(ledger, "reserve_send", lambda *a, **k: verdict)
    monkeypatch.setattr(ledger, "mark_sent",
                        lambda tid, stage, **kw: calls["sent"].append((tid, stage, kw)))
    monkeypatch.setattr(ledger, "takeover_send",
                        lambda tid, stage: calls["taken"].append(stage) or takeover)
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda tid: [{"id": "m1"}])
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda msgs, mid: alex_replied)
    return calls


def test_acquired_lock_lets_the_caller_send(monkeypatch):
    _wire(monkeypatch, "acquired")
    assert responder._claim_send("t", "s", {}, "m1") is None


def test_live_and_finished_sends_stand_down(monkeypatch):
    for verdict in ("already-sent", "in-flight"):
        _wire(monkeypatch, verdict)
        assert responder._claim_send("t", "s", {}, "m1") == f"skipped:{verdict}"


def test_recover_backfills_when_alex_already_replied(monkeypatch):
    calls = _wire(monkeypatch, "recover", alex_replied=True)
    assert responder._claim_send("t", "s", {}, "m1") == "skipped:recovered"
    assert calls["sent"] == [("t", "s", {"recovered": "backfilled"})]
    assert calls["taken"] == []


def test_send_stage_keeps_its_own_recover_strings(monkeypatch):
    """send_stage's two strings predate the shared helper and are passed in,
    not unified, so stored outcomes read exactly as they did before."""
    calls = _wire(monkeypatch, "recover", alex_replied=True)
    out = responder._claim_send(
        "t", "s", {}, "m1", recovered_mark="backfilled-from-gmail",
        recovered_result="skipped:recovered-already-sent")
    assert out == "skipped:recovered-already-sent"
    assert calls["sent"][0][2] == {"recovered": "backfilled-from-gmail"}


def test_lost_takeover_never_sends(monkeypatch):
    _wire(monkeypatch, "recover", takeover=False)
    assert responder._claim_send("t", "s", {}, "m1") == "skipped:takeover-lost"


def test_won_takeover_lets_the_caller_send(monkeypatch):
    calls = _wire(monkeypatch, "recover", takeover=True)
    assert responder._claim_send("t", "s", {}, "m1") is None
    assert calls["taken"] == ["s"]


def test_review_pass_is_transparent(monkeypatch):
    monkeypatch.setattr(responder, "review_gate", lambda *a, **k: (True, ""))
    assert responder._review_or_fail("t", "s", "body", "booking_new") is None


def test_review_block_marks_failed_and_escalates(monkeypatch):
    seen = {}
    monkeypatch.setattr(responder, "review_gate", lambda *a, **k: (False, "why"))
    monkeypatch.setattr(ledger, "mark_failed",
                        lambda tid, stage, err: seen.update(failed=(tid, stage, err)))
    monkeypatch.setattr(responder, "_escalate_review_block",
                        lambda tid, reason, template: seen.update(
                            escalated=(tid, reason, template)))
    assert responder._review_or_fail("t", "s", "body", "booking_new") == \
        "no-send:review-blocked"
    assert seen["failed"] == ("t", "s", "review-blocked: why")
    assert seen["escalated"] == ("t", "why", "booking_new")
