"""The content-hash gate: Zillow's duplicate copies vs. the stranded renter.

`claim_content_hash` decides whether a renter's words have been seen before.
It had no test at all, and both ways of getting it wrong have a renter on the
other end:

  * fail open and Zillow's second notification copy of the same message (new
    Gmail id, identical words) earns the renter a second identical reply;
  * fail closed and a thread whose send blew up can never be retried -
    /reprocess answers "dup-content" forever while the renter waits (mikayla
    + Jessica, 2026-08-29).

The failed-send exemption that fixes the second case carries a specific
counter-rule in the code: it must NOT refresh `created_at`, because the
refresh moved the claim clock past the failure and made the SECOND retry a
dupe again (Schneider, 2026-08-30, three reprocess rounds). Nothing pinned
that, so the comment was the only thing keeping the fix in place.

Every test drives the production sequence a real inbound message takes -
claim_message, then claim_content_hash, then record_message_outcome - against
a Firestore stand-in that keeps create-once and server-timestamp semantics,
and asserts on the documents the ledger actually wrote.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import fake_firestore  # noqa: E402
import ledger  # noqa: E402

THREAD = "1a17c18a5f6ca383"

# A real Zillow relay body, as extract_renter_text hands it over.
RENTER_TEXT = ("Hi Alex, I'm interested in 30209 N Yucca Dr. I would like to "
               "check it out tomorrow if that works. Is it still available?")


def _hash_key(text):
    return f"{THREAD}__{ledger.content_hash(text)}"


def _created_at(db, text):
    return db.doc("zillow_msg_hashes", _hash_key(text))["created_at"]


# ---------------------------------------------------------------- first pass

def test_first_sighting_claims_the_hash(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)

    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    # Keyed by thread + a 16-char digest of the text, so the same words on a
    # different thread are a different claim.
    assert db.ids("zillow_msg_hashes") == [_hash_key(RENTER_TEXT)]
    assert len(ledger.content_hash(RENTER_TEXT)) == 16
    assert isinstance(_created_at(db, RENTER_TEXT), datetime)


def test_zillows_duplicate_copy_is_refused(monkeypatch):
    """Same words arriving again as a fresh Gmail message id: no second reply."""
    fake_firestore.install(monkeypatch, ledger)
    ledger.claim_message("19a4c1f2b3d5e6f7", THREAD)
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True

    ledger.claim_message("19a4c1f2b3d5e700", THREAD)   # Zillow's second copy
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is False


def test_the_copy_is_caught_through_whitespace_and_case(monkeypatch):
    """Zillow's copies differ in casing and trailing whitespace; the hash is
    taken over stripped, lowercased text so they still collide."""
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    assert ledger.claim_content_hash(
        THREAD, "  " + RENTER_TEXT.upper() + "\n\n") is False


def test_a_different_message_on_the_same_thread_passes(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    assert ledger.claim_content_hash(THREAD, "Yes, tomorrow at 11 works!") is True


def test_the_same_words_on_another_thread_pass(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    assert ledger.claim_content_hash("1a16eec59561deee", RENTER_TEXT) is True


# ---------------------------------------------------------------- 48h window

def test_the_same_words_a_week_later_are_a_genuine_resend(monkeypatch):
    """A renter writing "yes" again a week apart means it again."""
    db = fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, "yes") is True
    old = datetime.now(timezone.utc) - timedelta(
        hours=ledger.CONTENT_HASH_WINDOW_H + 24)
    db.doc("zillow_msg_hashes", _hash_key("yes"))["created_at"] = old

    assert ledger.claim_content_hash(THREAD, "yes") is True
    # Outside the window the claim clock restarts, so the next duplicate copy
    # of this fresh sighting is still caught.
    assert _created_at(db, "yes") > old
    assert ledger.claim_content_hash(THREAD, "yes") is False


def test_inside_the_window_the_duplicate_stays_refused(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    recent = datetime.now(timezone.utc) - timedelta(
        hours=ledger.CONTENT_HASH_WINDOW_H - 1)
    db.doc("zillow_msg_hashes", _hash_key(RENTER_TEXT))["created_at"] = recent

    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is False
    assert _created_at(db, RENTER_TEXT) == recent    # untouched


# -------------------------------------------- the strand: retry after failure

def _stranded(db, message_id="19a4c1f2b3d5e6f7", outcome="skipped:send-failed"):
    """Replay what a stranded thread really did: claim the message, claim the
    text, then record the send failure that left the renter with nothing.

    The ordering matters and is not contrived - claim_message stamps
    processed_at a beat BEFORE claim_content_hash stamps created_at in the
    same request, so the failing message always looks slightly OLDER than the
    claim it stranded. That is what the exemption's 10-minute grace is for.
    """
    ledger.claim_message(message_id, THREAD)
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    assert db.doc("zillow_messages", message_id)["processed_at"] <= \
        _created_at(db, RENTER_TEXT)
    ledger.record_message_outcome(message_id, outcome)


def test_a_failed_send_lets_reprocess_through(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    _stranded(db)

    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True


def test_the_exemption_does_not_move_the_claim_clock(monkeypatch):
    """The Schneider rule. Refreshing created_at here pushes the claim past
    the recorded failure, so the exemption stops firing and the SECOND retry
    is called a dupe again - which is exactly how one renter needed three
    reprocess rounds and still sat unanswered."""
    db = fake_firestore.install(monkeypatch, ledger)
    _stranded(db)
    claimed_at = _created_at(db, RENTER_TEXT)

    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    assert _created_at(db, RENTER_TEXT) == claimed_at

    # Retries keep passing until one actually succeeds.
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True


def test_a_successful_send_keeps_the_gate_shut(monkeypatch):
    """The renter DID get the reply, so the duplicate copy must still bounce."""
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.claim_message("19a4c1f2b3d5e6f7", THREAD)
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True
    ledger.record_message_outcome("19a4c1f2b3d5e6f7", "sent")
    claimed_at = _created_at(db, RENTER_TEXT)

    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is False
    assert _created_at(db, RENTER_TEXT) == claimed_at


def test_a_failure_on_another_thread_does_not_open_this_gate(monkeypatch):
    """The exemption is scoped by thread_id; a neighbour's failed send must
    not license a duplicate reply here."""
    db = fake_firestore.install(monkeypatch, ledger)
    ledger.claim_message("19a4c1f2b3d5e6f7", THREAD)
    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True

    ledger.claim_message("19a4c1f2b3d5e800", "1a16eec59561deee")
    ledger.record_message_outcome("19a4c1f2b3d5e800", "skipped:send-failed")

    assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is False


def test_every_recorded_failure_outcome_lifts_the_gate(monkeypatch):
    """The outcome strings the responder really writes. The prefix tuple once
    listed "no-send:send-failed", which no caller writes, so the exemption
    never fired for a plain Composio send failure (review 2026-11-04)."""
    for i, outcome in enumerate(("skipped:send-failed",
                                 "skipped:send-failed-event-created",
                                 "skipped:event-failed",
                                 "no-send:calendar-error",
                                 "error:unhandled")):
        db = fake_firestore.install(monkeypatch, ledger)
        _stranded(db, message_id=f"19a4c1f2b3d5e8{i:02d}", outcome=outcome)
        assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is True, outcome


def test_a_benign_outcome_does_not_lift_the_gate(monkeypatch):
    for i, outcome in enumerate(("skipped:dup-content", "classified",
                                 "no-send:benign", "no-send:review-blocked")):
        db = fake_firestore.install(monkeypatch, ledger)
        _stranded(db, message_id=f"19a4c1f2b3d5e9{i:02d}", outcome=outcome)
        assert ledger.claim_content_hash(THREAD, RENTER_TEXT) is False, outcome


def test_a_firestore_error_fails_closed(monkeypatch):
    """If the exemption check cannot run we must not guess our way into a
    duplicate renter email - the ledger treats it as a dupe."""
    db = fake_firestore.install(monkeypatch, ledger)
    _stranded(db)

    def boom():
        raise RuntimeError("503 DEADLINE_EXCEEDED")

    monkeypatch.setattr(ledger, "init_db", boom)
    assert ledger._thread_send_failed_since(THREAD, datetime.now(timezone.utc)) \
        is False
