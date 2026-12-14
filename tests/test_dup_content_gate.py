"""The content-hash gate (ledger.claim_content_hash) — Zillow sends the same
renter words twice under two message ids, and this is what stops the second
copy from earning a second reply.

It has no direct test. The failed-send exemption inside it has three production
incidents behind it (mikayla + Jessica 8/29, Schneider 8/30) and exactly one
test, of the helper it calls, not of the gate itself. Both directions cost:
a gate that opens too easily emails a renter twice, a gate that never reopens
leaves a renter whose send failed stranded through every /reprocess.
"""
from datetime import datetime, timedelta, timezone

import fake_firestore
import ledger

THREAD = "1a17c18a5f6ca383"          # Victor / 30209 N Yucca Dr
OTHER_THREAD = "1a16eec59561deee"
TEXT = "I would like to check it out tomorrow"


def _now():
    return datetime.now(timezone.utc)


def _hash_key(thread_id, text):
    return f"zillow_msg_hashes/{thread_id}__{ledger.content_hash(text)}"


def _msg(thread_id, outcome, processed_at):
    return {"thread_id": thread_id, "outcome": outcome,
            "processed_at": processed_at}


# ---------------------------------------------------------------- the gate

def test_first_sighting_claims_the_text(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, TEXT) is True
    doc = db.docs[_hash_key(THREAD, TEXT)]
    assert isinstance(doc["created_at"], datetime)


def test_zillows_duplicate_copy_is_refused(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, TEXT) is True
    assert ledger.claim_content_hash(THREAD, TEXT) is False


def test_requoted_copy_with_different_whitespace_and_case_is_the_same_claim(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, TEXT) is True
    assert ledger.claim_content_hash(
        THREAD, "  I Would Like To Check It Out Tomorrow\n") is False


def test_a_second_genuine_message_on_the_thread_is_not_a_duplicate(monkeypatch):
    # Melissa 2026-08-23: two real messages 13 seconds apart.
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, "I can do 2pm today!") is True
    assert ledger.claim_content_hash(THREAD, "or anytime today") is True


def test_the_same_words_from_a_different_renter_are_not_a_duplicate(monkeypatch):
    # Two renters both answering "yes" must both be heard.
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.claim_content_hash(THREAD, "yes") is True
    assert ledger.claim_content_hash(OTHER_THREAD, "yes") is True


def test_a_claim_older_than_the_window_reopens_and_is_refreshed(monkeypatch):
    # "yes" twice a week apart is a genuine re-send, not a duplicate copy.
    stale = _now() - timedelta(hours=ledger.CONTENT_HASH_WINDOW_H + 1)
    db = fake_firestore.install(
        monkeypatch, ledger, {_hash_key(THREAD, "yes"): {"created_at": stale}})
    assert ledger.claim_content_hash(THREAD, "yes") is True
    assert db.docs[_hash_key(THREAD, "yes")]["created_at"] > stale


def test_a_claim_inside_the_window_stays_shut(monkeypatch):
    fresh = _now() - timedelta(hours=ledger.CONTENT_HASH_WINDOW_H - 1)
    fake_firestore.install(
        monkeypatch, ledger, {_hash_key(THREAD, TEXT): {"created_at": fresh}})
    assert ledger.claim_content_hash(THREAD, TEXT) is False


# -------------------------------------------- the strand exemption (8/29, 8/30)

def test_a_send_that_failed_after_the_claim_makes_a_reprocess_a_retry(monkeypatch):
    claimed = _now() - timedelta(minutes=30)
    fake_firestore.install(monkeypatch, ledger, {
        _hash_key(THREAD, TEXT): {"created_at": claimed},
        "zillow_messages/1a0545afd0fe9807":
            _msg(THREAD, "skipped:send-failed", claimed),
    })
    assert ledger.claim_content_hash(THREAD, TEXT) is True


def test_every_reprocess_keeps_passing_until_one_actually_sends(monkeypatch):
    """Schneider, 2026-08-30: the exemption refreshed created_at, which moved
    the claim clock past the failure and made the SECOND /reprocess a dupe
    again — three rounds, renter still stranded. The claim must stay anchored
    to the original processing."""
    claimed = _now() - timedelta(minutes=30)
    db = fake_firestore.install(monkeypatch, ledger, {
        _hash_key(THREAD, TEXT): {"created_at": claimed},
        "zillow_messages/1a0545afd0fe9807":
            _msg(THREAD, "skipped:send-failed", claimed),
    })
    assert ledger.claim_content_hash(THREAD, TEXT) is True
    assert ledger.claim_content_hash(THREAD, TEXT) is True
    assert ledger.claim_content_hash(THREAD, TEXT) is True
    assert db.docs[_hash_key(THREAD, TEXT)]["created_at"] == claimed


def test_a_failure_stamped_just_before_the_claim_still_lifts_the_gate(monkeypatch):
    """claim_message stamps processed_at a beat BEFORE claim_content_hash
    stamps created_at in the same request, so the very failure that stranded
    the hash always looks slightly older than the claim (Mitchell, 8/29)."""
    claimed = _now() - timedelta(minutes=30)
    fake_firestore.install(monkeypatch, ledger, {
        _hash_key(THREAD, TEXT): {"created_at": claimed},
        "zillow_messages/1a0545afd0fe9807":
            _msg(THREAD, "skipped:send-failed", claimed - timedelta(seconds=2)),
    })
    assert ledger.claim_content_hash(THREAD, TEXT) is True


def test_a_failure_from_earlier_work_does_not_lift_the_gate(monkeypatch):
    # Older than the 10-minute grace: it belongs to a different message, and
    # reopening on it would email this renter twice.
    claimed = _now() - timedelta(minutes=30)
    fake_firestore.install(monkeypatch, ledger, {
        _hash_key(THREAD, TEXT): {"created_at": claimed},
        "zillow_messages/1a0504f3183c6691":
            _msg(THREAD, "skipped:send-failed", claimed - timedelta(hours=4)),
    })
    assert ledger.claim_content_hash(THREAD, TEXT) is False


def test_another_threads_failure_does_not_lift_this_threads_gate(monkeypatch):
    claimed = _now() - timedelta(minutes=30)
    fake_firestore.install(monkeypatch, ledger, {
        _hash_key(THREAD, TEXT): {"created_at": claimed},
        "zillow_messages/1a0545afd0fe9807":
            _msg(OTHER_THREAD, "skipped:send-failed", claimed),
    })
    assert ledger.claim_content_hash(THREAD, TEXT) is False


def test_a_clean_outcome_on_the_thread_keeps_the_gate_shut(monkeypatch):
    claimed = _now() - timedelta(minutes=30)
    fake_firestore.install(monkeypatch, ledger, {
        _hash_key(THREAD, TEXT): {"created_at": claimed},
        "zillow_messages/1a0545afd0fe9807": _msg(THREAD, "sent", claimed),
        "zillow_messages/1a0504f3183c6691":
            _msg(THREAD, "skipped:dup-content", claimed),
    })
    assert ledger.claim_content_hash(THREAD, TEXT) is False


def test_each_outcome_the_send_paths_actually_write_lifts_the_gate(monkeypatch):
    """The exemption's prefix list once named "no-send:send-failed", which no
    caller writes, so a plain Composio send failure never qualified (review
    2026-11-04). These are the strings responder.py really records."""
    claimed = _now() - timedelta(minutes=30)
    for outcome in ("skipped:send-failed",
                    "skipped:send-failed-event-created",
                    "skipped:event-failed",
                    "error:RuntimeError",
                    "no-send:calendar-error"):
        fake_firestore.install(monkeypatch, ledger, {
            _hash_key(THREAD, TEXT): {"created_at": claimed},
            "zillow_messages/1a0545afd0fe9807": _msg(THREAD, outcome, claimed),
        })
        assert ledger.claim_content_hash(THREAD, TEXT) is True, outcome


def test_an_unreadable_messages_query_fails_toward_treating_it_as_a_duplicate(monkeypatch):
    """A Firestore read error must not become a second email to a renter."""
    claimed = _now() - timedelta(minutes=30)
    db = fake_firestore.install(
        monkeypatch, ledger, {_hash_key(THREAD, TEXT): {"created_at": claimed}})

    real_collection = db.collection

    def _explode(name):
        if name == "zillow_messages":
            raise RuntimeError("503 failed to connect to all addresses")
        return real_collection(name)

    monkeypatch.setattr(db, "collection", _explode)
    assert ledger.claim_content_hash(THREAD, TEXT) is False
