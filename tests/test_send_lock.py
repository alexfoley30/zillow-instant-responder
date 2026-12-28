"""The send lock itself: ledger.reserve_send / takeover_send.

`zillow_sends/{thread}__{stage}` is the one thing standing between a renter
and a second copy of the same email, and ledger.py says so in its first
paragraph. Every responder test monkeypatches `reserve_send` to return
"acquired" (it has to - it is testing the reply logic, not the lock), so
until now the four-way verdict, the 10-minute reserve TTL, the 3-attempt
give-up and the takeover transaction had no test at all. These drive the
real functions against an in-memory Firestore that keeps create()'s
AlreadyExists semantics.

Stage keys and meta are the shapes responder.send_stage actually writes.
"""

import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import fake_firestore  # noqa: E402
import ledger  # noqa: E402
import responder  # noqa: E402
import templates as T  # noqa: E402

THREAD = "199a4c0f2b7e5d81"
RELAY = "jessica.4k2p9@convo.zillow.com"
ADDR = "2118 S El Marino, Mesa, AZ, 85202"
META = {"template": "first_reply", "to_relay": RELAY,
        "trigger_message_id": "199a4c0f2b7e5d82"}


def _db(monkeypatch):
    return fake_firestore.install(
        monkeypatch, ledger,
        fake_firestore.Clock(datetime(2026, 12, 28, 19, 30, tzinfo=timezone.utc)))


# ------------------------------------------------------------- reserve_send

def test_first_reservation_is_acquired_and_recorded(monkeypatch):
    db = _db(monkeypatch)
    assert ledger.reserve_send(THREAD, "first_reply", META) == "acquired"
    doc = db.doc(f"zillow_sends/{THREAD}__first_reply")
    assert doc["status"] == "reserved"
    assert doc["attempts"] == 1
    assert doc["template"] == "first_reply"
    assert doc["reserved_at"] == db.clock.now


def test_second_worker_within_ttl_is_told_in_flight(monkeypatch):
    db = _db(monkeypatch)
    assert ledger.reserve_send(THREAD, "first_reply", META) == "acquired"
    db.clock.advance(minutes=ledger.RESERVE_TTL_MIN - 1)
    assert ledger.reserve_send(THREAD, "first_reply", META) == "in-flight"
    # The loser must not have touched the winner's reservation.
    assert db.doc(f"zillow_sends/{THREAD}__first_reply")["attempts"] == 1


def test_reservation_after_a_real_send_is_already_sent(monkeypatch):
    _db(monkeypatch)
    ledger.reserve_send(THREAD, "first_reply", META)
    ledger.mark_sent(THREAD, "first_reply")
    assert ledger.reserve_send(THREAD, "first_reply", META) == "already-sent"


def test_abandoned_send_is_terminal_not_retried(monkeypatch):
    _db(monkeypatch)
    ledger.reserve_send(THREAD, "nudge", META)
    ledger.mark_abandoned(THREAD, "nudge", "thread LEASED")
    assert ledger.reserve_send(THREAD, "nudge", META) == "already-sent"


def test_reservation_stale_past_the_ttl_is_recoverable(monkeypatch):
    db = _db(monkeypatch)
    ledger.reserve_send(THREAD, "first_reply", META)
    db.clock.advance(minutes=ledger.RESERVE_TTL_MIN + 1)
    assert ledger.reserve_send(THREAD, "first_reply", META) == "recover"


def test_failed_send_is_recoverable_until_three_attempts(monkeypatch):
    db = _db(monkeypatch)
    ledger.reserve_send(THREAD, "book_confirm", META)
    ledger.mark_failed(THREAD, "book_confirm", "Composio 502")
    assert ledger.reserve_send(THREAD, "book_confirm", META) == "recover"
    # attempts is bumped by takeover, not by reserve; walk it to the give-up
    # line the way recovery actually does.
    ledger.takeover_send(THREAD, "book_confirm")
    ledger.mark_failed(THREAD, "book_confirm", "Composio 502")
    db.clock.advance(minutes=ledger.RESERVE_TTL_MIN + 1)
    ledger.takeover_send(THREAD, "book_confirm")
    ledger.mark_failed(THREAD, "book_confirm", "Composio 502")
    assert db.doc(f"zillow_sends/{THREAD}__book_confirm")["attempts"] == 3
    assert ledger.reserve_send(THREAD, "book_confirm", META) == "already-sent"


def test_stage_keys_do_not_share_a_lock(monkeypatch):
    _db(monkeypatch)
    assert ledger.reserve_send(THREAD, "first_reply", META) == "acquired"
    assert ledger.reserve_send(THREAD, "nudge", META) == "acquired"


def test_threads_do_not_share_a_lock(monkeypatch):
    _db(monkeypatch)
    assert ledger.reserve_send(THREAD, "first_reply", META) == "acquired"
    assert ledger.reserve_send("199a4c0f2b7e5d99", "first_reply", META) == "acquired"


# ------------------------------------------------------------ takeover_send

def test_takeover_claims_a_stale_reservation_and_counts_the_attempt(monkeypatch):
    db = _db(monkeypatch)
    ledger.reserve_send(THREAD, "first_reply", META)
    db.clock.advance(minutes=ledger.RESERVE_TTL_MIN + 5)
    assert ledger.takeover_send(THREAD, "first_reply") is True
    doc = db.doc(f"zillow_sends/{THREAD}__first_reply")
    assert doc["attempts"] == 2
    assert doc["reserved_at"] == db.clock.now


def test_takeover_refuses_a_send_that_already_went_out(monkeypatch):
    db = _db(monkeypatch)
    ledger.reserve_send(THREAD, "first_reply", META)
    ledger.mark_sent(THREAD, "first_reply")
    db.clock.advance(hours=4)
    assert ledger.takeover_send(THREAD, "first_reply") is False
    assert db.doc(f"zillow_sends/{THREAD}__first_reply")["status"] == "sent"


def test_takeover_refuses_an_abandoned_send(monkeypatch):
    _db(monkeypatch)
    ledger.reserve_send(THREAD, "nudge", META)
    ledger.mark_abandoned(THREAD, "nudge", "review-blocked, escalated at block time")
    assert ledger.takeover_send(THREAD, "nudge") is False


def test_takeover_refuses_a_live_reservation(monkeypatch):
    db = _db(monkeypatch)
    ledger.reserve_send(THREAD, "first_reply", META)
    db.clock.advance(minutes=ledger.RESERVE_TTL_MIN - 1)
    assert ledger.takeover_send(THREAD, "first_reply") is False
    assert db.doc(f"zillow_sends/{THREAD}__first_reply")["attempts"] == 1


# -------------------------------------------- the lock under send_stage

def _wire_send(monkeypatch):
    sent = []
    monkeypatch.setattr(responder, "dry_run", lambda: False)
    monkeypatch.setattr(responder, "review_gate", lambda *a, **k: (True, ""))
    monkeypatch.setattr(responder.gm, "send_reply",
                        lambda t, r, b: sent.append((t, r, b)))
    monkeypatch.setattr(responder.gm, "modify_labels", lambda *a, **k: None)
    monkeypatch.setattr(responder.gm, "fetch_thread", lambda t: [])
    monkeypatch.setattr(responder.gm, "alex_replied_after", lambda m, i: False)
    return sent


def test_two_deliveries_of_one_inquiry_send_one_email(monkeypatch):
    """The duplicate-webhook case the lock exists for: the renter gets the
    availability ask once, and the second attempt reports why it stopped."""
    db = _db(monkeypatch)
    sent = _wire_send(monkeypatch)
    body = T.availability_ask("Jessica", ADDR)

    first = responder.send_stage(THREAD, "first_reply", RELAY, body, [], [],
                                 {"template": "availability_ask"})
    second = responder.send_stage(THREAD, "first_reply", RELAY, body, [], [],
                                  {"template": "availability_ask"})

    assert first == "sent"
    assert second == "skipped:already-sent"
    assert len(sent) == 1
    thread_id, relay, out = sent[0]
    assert (thread_id, relay) == (THREAD, RELAY)
    assert "Hi Jessica," in out
    assert ADDR in out
    assert T.APP_LINK in out
    assert db.doc(f"zillow_sends/{THREAD}__first_reply")["status"] == "sent"


def test_concurrent_delivery_during_the_send_is_skipped_not_resent(monkeypatch):
    """Second webhook arrives while the first reply is mid-flight: the lock
    is still 'reserved' and fresh, so nothing goes out twice."""
    _db(monkeypatch)
    sent = _wire_send(monkeypatch)
    body = T.availability_ask("Jessica", ADDR)

    def send_then_reenter(thread_id, relay, out):
        sent.append((thread_id, relay, out))
        # While we are inside Composio, the duplicate delivery lands.
        assert responder.send_stage(THREAD, "first_reply", RELAY, body, [], [],
                                    {"template": "availability_ask"}) \
            == "skipped:in-flight"

    monkeypatch.setattr(responder.gm, "send_reply", send_then_reenter)
    assert responder.send_stage(THREAD, "first_reply", RELAY, body, [], [],
                                {"template": "availability_ask"}) == "sent"
    assert len(sent) == 1


def test_send_failure_leaves_the_lock_retryable_with_the_error(monkeypatch):
    db = _db(monkeypatch)
    _wire_send(monkeypatch)

    def boom(*a):
        raise RuntimeError("Composio 502 Bad Gateway")

    monkeypatch.setattr(responder.gm, "send_reply", boom)
    result = responder.send_stage(THREAD, "first_reply", RELAY,
                                  T.availability_ask("Jessica", ADDR), [], [],
                                  {"template": "availability_ask"})
    assert result == "skipped:send-failed"
    doc = db.doc(f"zillow_sends/{THREAD}__first_reply")
    assert doc["status"] == "failed"
    assert "502" in doc["error"]
    # A failed send is not a sent send: recovery may pick it up.
    assert ledger.reserve_send(THREAD, "first_reply", META) == "recover"
