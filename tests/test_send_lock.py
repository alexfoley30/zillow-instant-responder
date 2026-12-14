"""The send lock (ledger.reserve_send / takeover_send) — the only thing standing
between one renter and two identical emails.

send_stage is "the ONLY function that sends renter email" and it sends exactly
when these two return the right verdict. Every other test in this suite stubs
them out (`lambda t, s, m: "acquired"`), so the real branching — which verdict a
sent / abandoned / in-flight / stale / give-up doc produces — has never been
exercised. Each wrong verdict has a price: "acquired" on a doc that already
sent is a duplicate email to a renter; "already-sent" on a doc that never sent
is a renter who waits forever.
"""
from datetime import datetime, timedelta, timezone

import fake_firestore
import ledger

THREAD = "1a16eec59561deee"          # Ashley / 1018 E Marigold Ln
STAGE = "reply__1a0545afd0fe9807"
KEY = f"{THREAD}__{STAGE}"
META = {"template": "counter", "to_relay": "relay@convo.zillow.com",
        "trigger_message_id": "1a0545afd0fe9807"}


def _now():
    return datetime.now(timezone.utc)


def _seed(monkeypatch, **doc):
    return fake_firestore.install(monkeypatch, ledger,
                                  {f"zillow_sends/{KEY}": doc})


# ---------------------------------------------------------------- reserve_send

def test_free_stage_is_acquired_and_the_lock_doc_records_the_send(monkeypatch):
    db = fake_firestore.install(monkeypatch, ledger)
    assert ledger.reserve_send(THREAD, STAGE, META) == "acquired"
    doc = db.docs[f"zillow_sends/{KEY}"]
    assert doc["status"] == "reserved"
    assert doc["attempts"] == 1
    assert doc["template"] == "counter"
    assert doc["trigger_message_id"] == "1a0545afd0fe9807"
    assert isinstance(doc["reserved_at"], datetime)


def test_already_sent_stage_is_refused_and_the_doc_is_left_untouched(monkeypatch):
    sent_at = _now() - timedelta(hours=3)
    db = _seed(monkeypatch, status="sent", sent_at=sent_at, attempts=1,
               template="counter")
    assert ledger.reserve_send(THREAD, STAGE, META) == "already-sent"
    # create() must not have overwritten the record: a clobbered status is a
    # reopened lock, and a reopened lock is a second email.
    assert db.docs[f"zillow_sends/{KEY}"] == {
        "status": "sent", "sent_at": sent_at, "attempts": 1,
        "template": "counter"}


def test_abandoned_stage_is_never_retried(monkeypatch):
    _seed(monkeypatch, status="abandoned", attempts=2,
          abandoned_reason="review-blocked, escalated at block time")
    assert ledger.reserve_send(THREAD, STAGE, META) == "already-sent"


def test_fresh_reservation_reads_as_another_worker_in_flight(monkeypatch):
    _seed(monkeypatch, status="reserved", attempts=1,
          reserved_at=_now() - timedelta(minutes=2))
    assert ledger.reserve_send(THREAD, STAGE, META) == "in-flight"


def test_reservation_older_than_the_ttl_is_recoverable(monkeypatch):
    _seed(monkeypatch, status="reserved", attempts=1,
          reserved_at=_now() - timedelta(minutes=ledger.RESERVE_TTL_MIN + 1))
    assert ledger.reserve_send(THREAD, STAGE, META) == "recover"


def test_reservation_with_no_timestamp_is_recoverable_not_in_flight(monkeypatch):
    # A doc whose SERVER_TIMESTAMP never landed must not pin the lock shut.
    _seed(monkeypatch, status="reserved", attempts=1, reserved_at=None)
    assert ledger.reserve_send(THREAD, STAGE, META) == "recover"


def test_a_failed_send_is_retried_until_the_third_attempt(monkeypatch):
    _seed(monkeypatch, status="failed", attempts=2,
          error="composio GMAIL_REPLY_TO_THREAD failed: 503")
    assert ledger.reserve_send(THREAD, STAGE, META) == "recover"


def test_three_failed_attempts_stop_retrying_and_wait_for_a_human(monkeypatch):
    _seed(monkeypatch, status="failed", attempts=3,
          error="composio GMAIL_REPLY_TO_THREAD failed: 503")
    assert ledger.reserve_send(THREAD, STAGE, META) == "already-sent"


def test_two_workers_racing_the_same_stage_produce_exactly_one_sender(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    first = ledger.reserve_send(THREAD, STAGE, META)
    second = ledger.reserve_send(THREAD, STAGE, META)
    assert (first, second) == ("acquired", "in-flight")


def test_the_lock_is_per_stage_so_a_later_reply_is_not_blocked(monkeypatch):
    fake_firestore.install(monkeypatch, ledger)
    assert ledger.reserve_send(THREAD, "first_reply", META) == "acquired"
    assert ledger.reserve_send(THREAD, "reply__1a05ff", META) == "acquired"
    assert ledger.reserve_send("1a17c18a5f6ca383", "first_reply", META) == "acquired"


# ---------------------------------------------------------------- takeover_send

def test_takeover_of_a_stale_reservation_succeeds_and_counts_the_attempt(monkeypatch):
    stale = _now() - timedelta(minutes=45)
    db = _seed(monkeypatch, status="reserved", attempts=1, reserved_at=stale,
               template="counter")
    assert ledger.takeover_send(THREAD, STAGE) is True
    doc = db.docs[f"zillow_sends/{KEY}"]
    assert doc["attempts"] == 2
    assert doc["status"] == "reserved"
    assert doc["reserved_at"] > stale
    assert doc["template"] == "counter"      # update(), not replace
    assert db.transactions[0].committed is True


def test_takeover_of_a_failed_doc_succeeds_regardless_of_age(monkeypatch):
    db = _seed(monkeypatch, status="failed", attempts=1,
               reserved_at=_now() - timedelta(seconds=30),
               error="composio GMAIL_REPLY_TO_THREAD failed: 503")
    assert ledger.takeover_send(THREAD, STAGE) is True
    assert db.docs[f"zillow_sends/{KEY}"]["attempts"] == 2


def test_takeover_never_reopens_a_sent_doc(monkeypatch):
    db = _seed(monkeypatch, status="sent", attempts=1,
               sent_at=_now() - timedelta(hours=1))
    assert ledger.takeover_send(THREAD, STAGE) is False
    assert db.docs[f"zillow_sends/{KEY}"]["status"] == "sent"
    assert db.docs[f"zillow_sends/{KEY}"]["attempts"] == 1


def test_takeover_never_reopens_an_abandoned_doc(monkeypatch):
    db = _seed(monkeypatch, status="abandoned", attempts=2,
               abandoned_reason="thread LEASED")
    assert ledger.takeover_send(THREAD, STAGE) is False
    assert db.docs[f"zillow_sends/{KEY}"]["attempts"] == 2


def test_takeover_loses_to_a_live_reservation(monkeypatch):
    db = _seed(monkeypatch, status="reserved", attempts=1,
               reserved_at=_now() - timedelta(minutes=1))
    assert ledger.takeover_send(THREAD, STAGE) is False
    assert db.docs[f"zillow_sends/{KEY}"]["attempts"] == 1


def test_a_transaction_that_cannot_commit_does_not_send(monkeypatch):
    # Any transaction race resolves toward NOT sending.
    from google.api_core.exceptions import Aborted
    fake_firestore.install(monkeypatch, ledger,
                           {f"zillow_sends/{KEY}": {
                               "status": "reserved", "attempts": 1,
                               "reserved_at": _now() - timedelta(minutes=45)}},
                           fail_on_commit=Aborted("contention"))
    assert ledger.takeover_send(THREAD, STAGE) is False
