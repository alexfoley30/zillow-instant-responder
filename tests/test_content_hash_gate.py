"""The duplicate-copy gate: ledger.claim_message / claim_content_hash.

Zillow delivers the same renter words more than once under different message
ids, so `zillow_msg_hashes` is what keeps a renter from getting two replies
to one message. The same doc is also what stranded renters: when a send blew
up AFTER the hash was claimed, every retry came back "dup-content" and the
renter got nothing (mikayla + Jessica 8/29, then Schneider 8/30 when the
first fix refreshed the claim clock and only the first retry got through).

Both of those are live-incident comments in ledger.py with no test under
them. These drive the real functions against an in-memory Firestore with
create()'s AlreadyExists semantics, writing the message docs through the
real `claim_message` / `record_message_outcome` the responder uses.
"""

import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import fake_firestore  # noqa: E402
import ledger  # noqa: E402

THREAD = "199a4c0f2b7e5d81"
OTHER_THREAD = "199b7711ce0042aa"
MSG = "199a4c0f2b7e5d82"

INQUIRY = ("Hi, I saw your listing for 2118 S El Marino and I'm interested. "
           "Is it still available?")
YES = "Yes that works for me"


def _db(monkeypatch):
    return fake_firestore.install(
        monkeypatch, ledger,
        fake_firestore.Clock(datetime(2026, 12, 28, 19, 30, tzinfo=timezone.utc)))


def _process(db, message_id, text, outcome):
    """One pass of the real pipeline order: claim the message id, then the
    content hash a beat later, then record how the send went."""
    claimed_msg = ledger.claim_message(message_id, THREAD)
    db.clock.advance(seconds=2)
    claimed_text = ledger.claim_content_hash(THREAD, text)
    if outcome is not None:
        ledger.record_message_outcome(message_id, outcome)
    return claimed_msg, claimed_text


# ----------------------------------------------------------- claim_message

def test_duplicate_webhook_delivery_of_one_message_is_claimed_once(monkeypatch):
    db = _db(monkeypatch)
    assert ledger.claim_message(MSG, THREAD) is True
    assert ledger.claim_message(MSG, THREAD) is False
    doc = db.doc(f"zillow_messages/{MSG}")
    assert doc["thread_id"] == THREAD
    assert doc["outcome"] == "claimed"


def test_outcome_is_recorded_without_losing_the_claim(monkeypatch):
    db = _db(monkeypatch)
    ledger.claim_message(MSG, THREAD)
    ledger.record_message_outcome(MSG, "sent", classification={"intent": "question"})
    doc = db.doc(f"zillow_messages/{MSG}")
    assert doc["outcome"] == "sent"
    assert doc["classification"] == {"intent": "question"}
    assert doc["thread_id"] == THREAD


# ------------------------------------------------------ claim_content_hash

def test_zillows_second_copy_of_the_same_words_is_refused(monkeypatch):
    _db(monkeypatch)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is True
    assert ledger.claim_content_hash(THREAD, INQUIRY) is False


def test_the_gate_ignores_case_and_surrounding_whitespace(monkeypatch):
    _db(monkeypatch)
    assert ledger.claim_content_hash(THREAD, YES) is True
    assert ledger.claim_content_hash(THREAD, "  yes that works for me\n") is False


def test_two_renters_saying_yes_are_not_each_others_duplicates(monkeypatch):
    _db(monkeypatch)
    assert ledger.claim_content_hash(THREAD, YES) is True
    assert ledger.claim_content_hash(OTHER_THREAD, YES) is True


def test_same_words_a_week_later_are_a_genuine_new_message(monkeypatch):
    db = _db(monkeypatch)
    assert ledger.claim_content_hash(THREAD, YES) is True
    db.clock.advance(hours=ledger.CONTENT_HASH_WINDOW_H + 1)
    assert ledger.claim_content_hash(THREAD, YES) is True
    # The window restarted, so an immediate echo is still caught.
    assert db.doc(f"zillow_msg_hashes/{THREAD}__{ledger.content_hash(YES)}"
                  )["created_at"] == db.clock.now
    assert ledger.claim_content_hash(THREAD, YES) is False


def test_inside_the_window_the_claim_still_holds(monkeypatch):
    db = _db(monkeypatch)
    assert ledger.claim_content_hash(THREAD, YES) is True
    db.clock.advance(hours=ledger.CONTENT_HASH_WINDOW_H - 1)
    assert ledger.claim_content_hash(THREAD, YES) is False


# -------------------------------- the strand exemption (8/29, 8/30 incidents)

def test_retry_after_a_failed_send_is_let_through(monkeypatch):
    """mikayla + Jessica, 8/29: the hash was claimed, then Composio failed,
    and the renter was never emailed. A retry is a retry, not a duplicate."""
    db = _db(monkeypatch)
    assert _process(db, MSG, INQUIRY, "skipped:send-failed") == (True, True)
    db.clock.advance(minutes=5)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is True


def test_a_second_reprocess_round_also_gets_through(monkeypatch):
    """Schneider, 8/30: the first fix refreshed created_at on the way out,
    which walked the claim clock forward past the failure and made the NEXT
    reprocess a duplicate again. Three rounds, renter still stranded. The
    claim must stay anchored to the original processing, so rounds spaced
    well past the 10-minute grace keep passing until a send succeeds."""
    db = _db(monkeypatch)
    _process(db, MSG, INQUIRY, "skipped:send-failed")
    db.clock.advance(minutes=20)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is True
    db.clock.advance(minutes=20)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is True
    db.clock.advance(minutes=20)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is True
    # The claim doc is still anchored where the first pass put it.
    key = f"zillow_msg_hashes/{THREAD}__{ledger.content_hash(INQUIRY)}"
    assert db.doc(key)["created_at"] < db.clock.now


def test_a_send_that_succeeded_does_not_reopen_the_gate(monkeypatch):
    """The exemption keys on failure outcomes only - otherwise every
    successfully answered thread would accept a duplicate reply forever."""
    db = _db(monkeypatch)
    assert _process(db, MSG, INQUIRY, "sent") == (True, True)
    db.clock.advance(minutes=5)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is False


@pytest.mark.parametrize("outcome", [
    "skipped:send-failed",
    "skipped:send-failed-event-created",
    "skipped:event-failed",
    "error: Composio 502 Bad Gateway",
    "no-send:calendar-error",
])
def test_each_recorded_failure_outcome_opens_the_exemption(monkeypatch, outcome):
    """The prefixes the send and booking paths actually write. The old tuple
    listed "no-send:send-failed", which no caller ever wrote, so the
    exemption never fired for a plain send failure (review 2026-11-04)."""
    db = _db(monkeypatch)
    _process(db, MSG, INQUIRY, outcome)
    db.clock.advance(minutes=5)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is True


def test_failure_stamped_just_before_the_claim_still_counts(monkeypatch):
    """The 10-minute grace: claim_message stamps processed_at BEFORE
    claim_content_hash stamps created_at in the same request, so the very
    message whose failure stranded the hash always looks slightly older."""
    db = _db(monkeypatch)
    ledger.claim_message(MSG, THREAD)
    ledger.record_message_outcome(MSG, "skipped:send-failed")
    db.clock.advance(minutes=9)          # inside the grace
    assert ledger.claim_content_hash(THREAD, INQUIRY) is True
    db.clock.advance(minutes=1)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is True


def test_an_old_unrelated_failure_does_not_disable_the_gate(monkeypatch):
    """A failure from hours earlier on the same thread is outside the grace,
    so today's duplicate copy is still refused."""
    db = _db(monkeypatch)
    ledger.claim_message("199a4c0f2b7e5d00", THREAD)
    ledger.record_message_outcome("199a4c0f2b7e5d00", "skipped:send-failed")
    db.clock.advance(hours=3)
    assert _process(db, MSG, YES, "sent") == (True, True)
    db.clock.advance(minutes=5)
    assert ledger.claim_content_hash(THREAD, YES) is False


def test_a_failure_on_another_thread_is_not_this_threads_business(monkeypatch):
    db = _db(monkeypatch)
    ledger.claim_message("199b7711ce0042ab", OTHER_THREAD)
    ledger.record_message_outcome("199b7711ce0042ab", "skipped:send-failed")
    assert _process(db, MSG, INQUIRY, "sent") == (True, True)
    db.clock.advance(minutes=1)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is False


def test_an_unreadable_messages_query_fails_toward_duplicate(monkeypatch):
    """The log line says "treating as dup": when the exemption check cannot
    run at all, the safe answer is to NOT send a second time."""
    db = _db(monkeypatch)
    _process(db, MSG, INQUIRY, "skipped:send-failed")
    db.clock.advance(minutes=5)

    real_collection = db.collection

    def flaky(name):
        if name == "zillow_messages":
            raise RuntimeError("firestore unavailable")
        return real_collection(name)

    monkeypatch.setattr(db, "collection", flaky)
    assert ledger.claim_content_hash(THREAD, INQUIRY) is False
