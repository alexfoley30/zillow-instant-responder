"""claim_stage is the one copy of the send-lock preamble that used to stand in
four hand-copied versions (send_stage, book_accepted_offer, and both halves of
_book_valid_slot). These pin the skip strings and the backfill markers, because
route_message records them as the message outcome and ledger's dup-content
exemption reads those outcomes back.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DRY_RUN", "true")

import responder  # noqa: E402


def _wire(monkeypatch, verdict, alex_replied=False, takeover=True):
    calls = {"sent": [], "fetched": [], "takeover": []}
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda tid, stage, meta: verdict)
    monkeypatch.setattr(responder.gm, "fetch_thread",
                        lambda tid: calls["fetched"].append(tid) or ["m"])
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda msgs, mid: alex_replied)
    monkeypatch.setattr(responder.ledger, "mark_sent",
                        lambda tid, stage, **kw: calls["sent"].append((tid, stage, kw)))
    monkeypatch.setattr(responder.ledger, "takeover_send",
                        lambda tid, stage: calls["takeover"].append(stage) or takeover)
    return calls


def test_acquired_lets_the_caller_send(monkeypatch):
    _wire(monkeypatch, "acquired")
    assert responder.claim_stage("t1", "first_reply", {}, "m1") is None


def test_already_sent_and_in_flight_skip(monkeypatch):
    _wire(monkeypatch, "already-sent")
    assert responder.claim_stage("t1", "s", {}, "m1") == "skipped:already-sent"
    _wire(monkeypatch, "in-flight")
    assert responder.claim_stage("t1", "s", {}, "m1") == "skipped:in-flight"


def test_recover_backfills_when_alex_already_answered(monkeypatch):
    calls = _wire(monkeypatch, "recover", alex_replied=True)
    # Booking paths keep their shorter marker and result string.
    assert responder.claim_stage("t1", "booked__e1", {}, "m1") == "skipped:recovered"
    assert calls["sent"] == [("t1", "booked__e1", {"recovered": "backfilled"})]


def test_recover_keeps_send_stage_own_marker(monkeypatch):
    calls = _wire(monkeypatch, "recover", alex_replied=True)
    out = responder.claim_stage(
        "t1", "first_reply", {}, "m1",
        recovered_marker="backfilled-from-gmail",
        recovered_result="skipped:recovered-already-sent")
    assert out == "skipped:recovered-already-sent"
    assert calls["sent"] == [("t1", "first_reply",
                              {"recovered": "backfilled-from-gmail"})]


def test_recover_takes_over_a_stale_doc(monkeypatch):
    calls = _wire(monkeypatch, "recover", alex_replied=False, takeover=True)
    assert responder.claim_stage("t1", "s", {}, "m1") is None
    assert calls["takeover"] == ["s"]


def test_lost_takeover_never_sends(monkeypatch):
    _wire(monkeypatch, "recover", alex_replied=False, takeover=False)
    assert responder.claim_stage("t1", "s", {}, "m1") == "skipped:takeover-lost"
