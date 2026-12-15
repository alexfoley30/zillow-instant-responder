"""The two shared primitives the 2026-12-15 abstraction audit pulled out of
nine and four copy-pasted blocks: responder.relabel and responder.claim_send.

relabel also closes a real leak. Two of the nine inline label blocks - the
decline relabel and the unanswered-question escalation - had lost the
dry_run() guard, so a shadow run relabeled live Gmail threads. Everything a
shadow run does belongs in zillow_shadow and nowhere else.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DRY_RUN", "true")

import ledger  # noqa: E402
import responder  # noqa: E402


def _label_spy(monkeypatch, fail=False):
    calls = {"labels": [], "pending": []}

    def _modify(thread_id, add, remove):
        if fail:
            raise RuntimeError("gmail 503")
        calls["labels"].append((thread_id, add, remove))

    monkeypatch.setattr(responder.gm, "modify_labels", _modify)
    monkeypatch.setattr(responder.ledger, "set_labels_pending",
                        lambda t, s, a, r: calls["pending"].append((t, s, a, r)))
    return calls


# ---------------------------------------------------------------- relabel

def test_relabel_writes_labels_when_live(monkeypatch):
    calls = _label_spy(monkeypatch)
    monkeypatch.setattr(responder, "dry_run", lambda: False)
    responder.relabel("t1", [responder.HANDLED_LABEL],
                      [responder.AWAITING_LABEL], "decline")
    assert calls["labels"] == [("t1", [responder.HANDLED_LABEL],
                                [responder.AWAITING_LABEL])]


def test_relabel_touches_nothing_in_dry_run(monkeypatch):
    calls = _label_spy(monkeypatch)
    monkeypatch.setattr(responder, "dry_run", lambda: True)
    responder.relabel("t1", [responder.HANDLED_LABEL],
                      [responder.AWAITING_LABEL], "decline")
    assert calls["labels"] == []


def test_relabel_skips_the_empty_call(monkeypatch):
    calls = _label_spy(monkeypatch)
    monkeypatch.setattr(responder, "dry_run", lambda: False)
    responder.relabel("t1", [], [], "nothing")
    assert calls["labels"] == []


def test_relabel_swallows_failure_and_queues_when_a_send_owns_it(monkeypatch):
    calls = _label_spy(monkeypatch, fail=True)
    monkeypatch.setattr(responder, "dry_run", lambda: False)
    responder.relabel("t1", [responder.HANDLED_LABEL], [], "booking",
                      queue_for="booked__e1")
    assert calls["pending"] == [("t1", "booked__e1", [responder.HANDLED_LABEL], [])]


def test_relabel_failure_without_a_send_doc_is_only_logged(monkeypatch):
    calls = _label_spy(monkeypatch, fail=True)
    monkeypatch.setattr(responder, "dry_run", lambda: False)
    responder.relabel("t1", [responder.NEEDS_REPLY_LABEL], [], "needs-reply")
    assert calls["pending"] == []  # no send doc to hang the retry on


# ------------------------------------- the two paths that used to leak

def test_unanswered_question_escalation_labels_nothing_in_dry_run(monkeypatch):
    """route_question's no-standing-rule branch: escalate, label, no send."""
    calls = _label_spy(monkeypatch)
    monkeypatch.setattr(responder, "dry_run", lambda: True)
    monkeypatch.setattr(responder, "needs_human", lambda *a, **k: None)
    out = responder.route_question("t1", "Dana", "1 Test St", "relay@x.com",
                                   "what year was the roof done?", "m1")
    assert out == "no-send:escalated"
    assert calls["labels"] == []


def test_decline_relabels_nothing_in_dry_run(monkeypatch):
    """A 'cancellation' with no showing behind it is a decline: relabel to
    handled, close the thread, send nothing (Kathy 2026-08-04)."""
    calls = _label_spy(monkeypatch)
    monkeypatch.setattr(responder, "dry_run", lambda: True)
    monkeypatch.setattr(responder.gm, "relay_from_thread", lambda m: "relay@x.com")
    monkeypatch.setattr(responder.gm, "thread_transcript", lambda m: "")
    monkeypatch.setattr(responder.llm, "classify_reply",
                        lambda *a, **k: {"intent": "cancellation",
                                         "time_candidates": [],
                                         "cancel_reason": None})
    monkeypatch.setattr(responder.ledger, "record_message_outcome",
                        lambda *a, **k: None)
    monkeypatch.setattr(responder.ledger, "upsert_thread", lambda *a, **k: None)
    monkeypatch.setattr(responder.ledger, "transition", lambda *a, **k: None)
    doc = {"renter_name": "Dana", "property_address": "1 Test St",
           "state": ledger.AWAITING_TIME}
    out = responder.handle_reply("t1", doc, [], "only need 3 months, thanks", "m1")
    assert out == "no-send:decline"
    assert calls["labels"] == []


# -------------------------------------------------------------- claim_send

def _claim_spy(monkeypatch, verdict, alex_replied=False, takeover=True):
    calls = {"sent": [], "takeover": []}
    monkeypatch.setattr(responder.ledger, "reserve_send",
                        lambda t, s, m: verdict)
    monkeypatch.setattr(responder.ledger, "mark_sent",
                        lambda t, s, **kw: calls["sent"].append((t, s, kw)))
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda t: [])
    monkeypatch.setattr(responder.gm, "alex_replied_after",
                        lambda msgs, mid: alex_replied)
    monkeypatch.setattr(responder.ledger, "takeover_send",
                        lambda t, s: calls["takeover"].append((t, s)) or takeover)
    return calls


def test_claim_send_returns_none_when_we_own_the_lock(monkeypatch):
    _claim_spy(monkeypatch, "acquired")
    assert responder.claim_send("t1", "first_reply", {}, "m1") is None


def test_claim_send_skips_an_already_sent_stage(monkeypatch):
    _claim_spy(monkeypatch, "already-sent")
    assert responder.claim_send("t1", "first_reply", {}, "m1") == "skipped:already-sent"


def test_claim_send_skips_an_in_flight_stage(monkeypatch):
    _claim_spy(monkeypatch, "in-flight")
    assert responder.claim_send("t1", "first_reply", {}, "m1") == "skipped:in-flight"


def test_recover_backfills_when_gmail_shows_alex_already_replied(monkeypatch):
    calls = _claim_spy(monkeypatch, "recover", alex_replied=True)
    out = responder.claim_send("t1", "first_reply", {}, "m1")
    assert out == "skipped:recovered-already-sent"
    assert calls["sent"] == [("t1", "first_reply",
                              {"recovered": "backfilled-from-gmail"})]
    assert calls["takeover"] == []  # nothing to take over


def test_recover_takes_over_a_stale_doc_and_proceeds(monkeypatch):
    calls = _claim_spy(monkeypatch, "recover", alex_replied=False, takeover=True)
    assert responder.claim_send("t1", "first_reply", {}, "m1") is None
    assert calls["takeover"] == [("t1", "first_reply")]


def test_losing_the_takeover_race_never_sends(monkeypatch):
    _claim_spy(monkeypatch, "recover", alex_replied=False, takeover=False)
    assert responder.claim_send("t1", "first_reply", {}, "m1") == "skipped:takeover-lost"
