"""ledger.claim_content_hash - the gate that decides whether a renter hears
from us twice or not at all.

It is the only thing standing between Zillow's duplicate notification copies
(new message_id, identical words) and a second identical email to the renter,
and the only thing that lets a stranded thread be reprocessed after a failed
send. Both failure directions cost something real, and every rule in it was
written after a live incident:

  * the 48h window (identical "yes" a week apart is a genuine re-send)
  * the failed-send exemption (mikayla + Jessica, 2026-08-29: /reprocess
    returned dup-content forever and the renters were stranded)
  * created_at is deliberately NOT refreshed by that exemption (Schneider,
    2026-08-30: refreshing moved the claim clock past the failure and made
    the SECOND retry a dupe again, three reprocess rounds)

The whole function was untested. These tests drive the real function against
an in-memory Firestore that keeps create()'s AlreadyExists semantics.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ledger  # noqa: E402
from _firestore_double import FakeFirestore  # noqa: E402

THREAD = "1a0504f3183c6691"
OTHER_THREAD = "1a0545afd0fe9807"
YES = "Yes, Wednesday at 5:30 works for me!"


class _Clock:
    def __init__(self, start):
        self.at = start

    def __call__(self):
        return self.at

    def advance(self, **kw):
        self.at = self.at + timedelta(**kw)


@pytest.fixture
def db(monkeypatch):
    clock = _Clock(datetime(2026, 8, 29, 18, 4, tzinfo=timezone.utc))
    fake = FakeFirestore(now=clock)
    fake.clock = clock
    monkeypatch.setattr(ledger, "init_db", lambda: fake)
    monkeypatch.setattr(ledger, "_now", clock)
    return fake


def _hash_doc(db, thread=THREAD, text=YES):
    key = f"{thread}__{ledger.content_hash(text)}"
    return db.data.get("zillow_msg_hashes", {}).get(key)


# ------------------------------------------------- first sighting vs dupe

def test_first_sighting_claims_the_text_and_stamps_the_window(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    doc = _hash_doc(db)
    assert doc is not None, "the claim must leave a create-once doc behind"
    assert doc["created_at"] == db.clock.at


def test_zillow_duplicate_copy_is_suppressed(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    db.clock.advance(seconds=40)
    assert ledger.claim_content_hash(THREAD, YES) is False


def test_duplicate_detection_ignores_case_and_outer_whitespace(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    assert ledger.claim_content_hash(
        THREAD, "  yes, wednesday at 5:30 WORKS for me!  \n") is False


def test_same_words_on_another_thread_are_a_different_renter(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    assert ledger.claim_content_hash(OTHER_THREAD, YES) is True
    assert _hash_doc(db, THREAD) is not None
    assert _hash_doc(db, OTHER_THREAD) is not None


def test_a_different_sentence_on_the_same_thread_is_not_a_dupe(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    assert ledger.claim_content_hash(
        THREAD, "Actually can we do Thursday instead?") is True


# ------------------------------------------------------------- 48h window

def test_identical_text_outside_the_48h_window_is_a_real_resend(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    first_claim = _hash_doc(db)["created_at"]
    db.clock.advance(hours=49)
    assert ledger.claim_content_hash(THREAD, YES) is True
    assert _hash_doc(db)["created_at"] == db.clock.at
    assert _hash_doc(db)["created_at"] > first_claim


def test_identical_text_just_inside_the_48h_window_is_still_a_dupe(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    db.clock.advance(hours=47, minutes=30)
    assert ledger.claim_content_hash(THREAD, YES) is False


# ------------------------------------------- failed-send strand exemption

def _strand(db, outcome="skipped:send-failed", processed_at=None):
    """A zillow_messages doc in the shape record_message_outcome writes."""
    db.data.setdefault("zillow_messages", {})["19966b1c2d3e4f50"] = {
        "thread_id": THREAD,
        "outcome": outcome,
        "processed_at": processed_at or db.clock.at,
    }


def test_a_failed_send_lets_the_renter_be_reprocessed(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    _strand(db)
    assert ledger.claim_content_hash(THREAD, YES) is True


def test_every_retry_keeps_passing_until_one_succeeds(db):
    """Schneider, 2026-08-30. The exemption must not refresh created_at: if it
    did, the claim clock would move past the failure and the second retry
    would be a dupe again."""
    assert ledger.claim_content_hash(THREAD, YES) is True
    anchored_at = _hash_doc(db)["created_at"]
    _strand(db)

    db.clock.advance(minutes=6)
    assert ledger.claim_content_hash(THREAD, YES) is True
    db.clock.advance(minutes=11)
    assert ledger.claim_content_hash(THREAD, YES) is True, \
        "the second reprocess round must not be refused as a duplicate"
    assert _hash_doc(db)["created_at"] == anchored_at, \
        "the claim stays anchored to the original processing"


def test_a_thread_that_sent_fine_keeps_the_gate_shut(db):
    assert ledger.claim_content_hash(THREAD, YES) is True
    _strand(db, outcome="replied:booking_confirmation")
    assert ledger.claim_content_hash(THREAD, YES) is False


def test_a_failure_from_before_the_claim_does_not_lift_the_gate(db):
    """Only a failure at or after the claim is the strand signature; an old
    failure from a previous conversation turn is not."""
    assert ledger.claim_content_hash(THREAD, YES) is True
    _strand(db, processed_at=db.clock.at - timedelta(hours=3))
    assert ledger.claim_content_hash(THREAD, YES) is False


def test_a_failure_moments_before_the_claim_still_counts(db):
    """claim_message stamps processed_at a beat BEFORE claim_content_hash
    stamps created_at in the same request, so the very message whose failure
    stranded the hash always looks slightly older than the claim (verified
    live on Mitchell's thread, 2026-08-29). The 10-minute grace covers it."""
    assert ledger.claim_content_hash(THREAD, YES) is True
    _strand(db, processed_at=db.clock.at - timedelta(minutes=2))
    assert ledger.claim_content_hash(THREAD, YES) is True
