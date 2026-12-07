"""THE send lock, exercised for real.

ledger.py: "We never decide to send based on anything except winning that
create." Every other responder test monkeypatches `reserve_send` to return
"acquired", so the function that decides whether a renter gets an email had
never run under test, and neither had `takeover_send`. Both failure
directions cost something real:

  * a wrong "acquired" sends the renter a second copy of an email we already
    sent - the exact class of bug the Firestore ledger was built to end;
  * a wrong "already-sent" / "in-flight" strands the renter in silence with
    a `sent` marker that stops anyone from retrying.

These tests run the real ledger against a Firestore stand-in that keeps
Firestore's semantics (create-once, server timestamps, Increment,
transactions - see fake_firestore), and assert on the documents the
production code actually wrote and the email that actually went out.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import fake_firestore  # noqa: E402
import ledger  # noqa: E402
import responder  # noqa: E402
import templates as T  # noqa: E402

# Real shapes from production: a Gmail thread id, the stage keys send_stage
# builds, and the meta a booking confirmation carries.
THREAD = "1a16eec59561deee"
FIRST_REPLY = "first_reply"
REPLY_STAGE = "reply__19a4c1f2b3d5e6f7"
META = {"template": "booking_confirmation", "address": "1641 E Coronado Rd",
        "renter": "Jessica"}


def _doc(db):
    return db.doc("zillow_sends", f"{THREAD}__{FIRST_REPLY}")


# ---------------------------------------------------------------- acquire

def test_first_reserve_acquires_and_writes_the_lock(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "acquired"

    doc = _doc(db)
    assert doc["status"] == "reserved"
    assert doc["attempts"] == 1
    assert isinstance(doc["reserved_at"], datetime)
    assert doc["reserved_at"].tzinfo is not None
    # The caller's meta is stored alongside, not dropped.
    assert doc["template"] == "booking_confirmation"
    assert doc["renter"] == "Jessica"
    # One doc per (thread, stage), keyed so two stages never collide.
    assert db.ids("zillow_sends") == [f"{THREAD}__{FIRST_REPLY}"]


def test_a_second_stage_on_the_same_thread_is_its_own_lock(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "acquired"
    assert ledger.reserve_send(THREAD, REPLY_STAGE, META) == "acquired"


# ---------------------------------------------------------------- refuse

def test_a_live_reservation_reads_in_flight(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    before = dict(_doc(db))

    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "in-flight"
    # The loser must not disturb the winner's lock.
    assert _doc(db) == before


def test_a_sent_stage_reads_already_sent(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    ledger.mark_sent(THREAD, FIRST_REPLY)

    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "already-sent"
    assert _doc(db)["status"] == "sent"
    assert isinstance(_doc(db)["sent_at"], datetime)


def test_an_abandoned_stage_is_never_retried(monkeypatch):
    # mark_abandoned is terminal: reality overtook the send (home leased, or a
    # human answered). Re-reserving it would mail a renter about a home that
    # is gone.
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    ledger.mark_abandoned(THREAD, FIRST_REPLY, "thread leased")

    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "already-sent"
    assert _doc(db)["abandoned_reason"] == "thread leased"


def test_a_failed_stage_gives_up_after_three_attempts(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    _doc(db)["attempts"] = 3
    ledger.mark_failed(THREAD, FIRST_REPLY, "Composio 500")

    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "already-sent"


# ---------------------------------------------------------------- recover

def test_a_stale_reservation_is_recoverable(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    # The worker that held it died; the reservation aged past the TTL.
    _doc(db)["reserved_at"] = (datetime.now(timezone.utc)
                               - timedelta(minutes=ledger.RESERVE_TTL_MIN + 1))

    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "recover"


def test_a_failed_stage_under_the_attempt_cap_is_recoverable(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    ledger.mark_failed(THREAD, FIRST_REPLY, "Composio timeout")

    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "recover"


def test_takeover_claims_a_stale_doc_and_counts_the_attempt(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    stale = (datetime.now(timezone.utc)
             - timedelta(minutes=ledger.RESERVE_TTL_MIN + 5))
    _doc(db)["reserved_at"] = stale

    assert ledger.takeover_send(THREAD, FIRST_REPLY) is True
    doc = _doc(db)
    assert doc["status"] == "reserved"
    assert doc["attempts"] == 2              # Increment applied, not reset
    assert doc["reserved_at"] > stale        # clock restarted for us


def test_takeover_refuses_a_sent_doc(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    ledger.mark_sent(THREAD, FIRST_REPLY)

    assert ledger.takeover_send(THREAD, FIRST_REPLY) is False
    assert _doc(db)["status"] == "sent"      # never resurrected to reserved


def test_takeover_refuses_a_live_reservation(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)

    assert ledger.takeover_send(THREAD, FIRST_REPLY) is False
    assert _doc(db)["attempts"] == 1         # the live worker keeps its lock


def test_takeover_refuses_an_abandoned_doc(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    ledger.mark_abandoned(THREAD, FIRST_REPLY, "renter answered by hand")

    assert ledger.takeover_send(THREAD, FIRST_REPLY) is False
    assert _doc(db)["status"] == "abandoned"


# ------------------------------------------- the lock through send_stage

def _wire_send(monkeypatch, thread_msgs=()):
    """Real ledger + real send_stage; only Gmail and the review LLM stubbed."""
    sent = []
    monkeypatch.setattr(responder, "dry_run", lambda: False)
    monkeypatch.setattr(responder, "review_gate", lambda *a, **k: (True, ""))
    monkeypatch.setattr(responder.gm, "send_reply",
                        lambda t, r, b: sent.append((t, r, b)))
    monkeypatch.setattr(responder.gm, "modify_labels", lambda *a, **k: None)
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda t: list(thread_msgs))
    monkeypatch.setattr(responder.gm, "alex_replied_after", lambda m, mid: False)
    return sent


def test_two_workers_on_one_message_send_exactly_one_email(monkeypatch):
    """A duplicate webhook delivery that slips past claim_message still only
    ever produces one renter email, because the second send loses the create.
    """
    db = fake_firestore.install(monkeypatch, ledger)
    sent = _wire_send(monkeypatch)
    body = T.booking_confirmation(
        "Jessica", "1641 E Coronado Rd, Phoenix, AZ 85006",
        "tomorrow, Tuesday, December 8, at 2:00 PM", "Alex Foley")

    first = responder.send_stage(THREAD, FIRST_REPLY, "relay@convo.zillow.com",
                                 body, [responder.AWAITING_LABEL], [], META,
                                 "19a4c1f2b3d5e6f7")
    second = responder.send_stage(THREAD, FIRST_REPLY, "relay@convo.zillow.com",
                                  body, [responder.AWAITING_LABEL], [], META,
                                  "19a4c1f2b3d5e6f7")

    assert first == "sent"
    assert second == "skipped:already-sent"
    assert len(sent) == 1
    assert sent[0][1] == "relay@convo.zillow.com"
    assert "You're all set" in sent[0][2]
    assert db.doc("zillow_sends", f"{THREAD}__{FIRST_REPLY}")["status"] == "sent"


def test_a_failed_send_leaves_the_stage_retryable(monkeypatch):
    """Composio dies mid-send: the renter got nothing, so the lock must not
    read as sent or the thread strands (the U3 strand signature)."""
    db = fake_firestore.install(monkeypatch, ledger)
    _wire_send(monkeypatch)
    boom = {"n": 0}

    def flaky(thread_id, relay, body):
        boom["n"] += 1
        if boom["n"] == 1:
            raise RuntimeError("Composio GMAIL_REPLY_TO_THREAD HTTP 503")

    monkeypatch.setattr(responder.gm, "send_reply", flaky)
    body = T.first_reply_fallback("Jessica", "1641 E Coronado Rd")

    assert responder.send_stage(THREAD, FIRST_REPLY, "relay@convo.zillow.com",
                                body, [], [], META, "m1") == "skipped:send-failed"
    doc = db.doc("zillow_sends", f"{THREAD}__{FIRST_REPLY}")
    assert doc["status"] == "failed"
    assert "503" in doc["error"]
    assert ledger.reserve_send(THREAD, FIRST_REPLY, META) == "recover"

    # Recovery path: Gmail confirms nothing went out, takeover wins, we send.
    assert responder.send_stage(THREAD, FIRST_REPLY, "relay@convo.zillow.com",
                                body, [], [], META, "m1") == "sent"
    assert boom["n"] == 2
    assert db.doc("zillow_sends", f"{THREAD}__{FIRST_REPLY}")["status"] == "sent"


def test_recovery_backfills_instead_of_resending_what_alex_already_sent(monkeypatch):
    """Stale lock, but Gmail shows a reply already went out after the trigger:
    mark it sent and send nothing. Resending here is the duplicate bug."""
    db = fake_firestore.install(monkeypatch, ledger)
    sent = _wire_send(monkeypatch)
    monkeypatch.setattr(responder.gm, "alex_replied_after", lambda m, mid: True)
    ledger.reserve_send(THREAD, FIRST_REPLY, META)
    db.doc("zillow_sends", f"{THREAD}__{FIRST_REPLY}")["reserved_at"] = (
        datetime.now(timezone.utc) - timedelta(minutes=ledger.RESERVE_TTL_MIN + 1))

    out = responder.send_stage(THREAD, FIRST_REPLY, "relay@convo.zillow.com",
                               "body", [], [], META, "19a4c1f2b3d5e6f7")

    assert out == "skipped:recovered-already-sent"
    assert sent == []
    doc = db.doc("zillow_sends", f"{THREAD}__{FIRST_REPLY}")
    assert doc["status"] == "sent"
    assert doc["recovered"] == "backfilled-from-gmail"
