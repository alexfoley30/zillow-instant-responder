"""The maintenance sweep that emails renters on its own: cron._nudge_and_close
(and the _age_needs_human pass it runs first).

This is the only loop in the service that starts a conversation with no renter
message in front of it, and it decides three things that cost something when
they are wrong: whether a leased home gets re-advertised (alondra, 8/4 - the
sweep told her "rented", then the nudge re-invited her to tour), whether a
renter who already replied gets talked over, and whether the one-nudge-ever
promise holds. None of it had a test.

Every test drives the real cron functions, the real ledger writes and the
real responder.send_stage, against an in-memory Firestore and the production
blocked-address list format. Only Gmail and the pre-send review are replaced.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import cron  # noqa: E402
import fake_firestore  # noqa: E402
import ledger  # noqa: E402
import responder  # noqa: E402
import templates as T  # noqa: E402

NOW = datetime(2026, 12, 28, 19, 30, tzinfo=timezone.utc)

# Straight out of scripts/sync_facts.py's BLOCKED_ADDRESSES.
BLOCKED = ["2118 S El Marino", "1110 E Redfield Rd", "26009 S New Town Dr"]

LIVE_ADDR = "10824 W Rio Vista Ln, Avondale, AZ, 85323"
LEASED_ADDR = "2118 S El Marino, Mesa, AZ, 85202"
RELAY = "shanice.8h3k1@convo.zillow.com"


class _Wire:
    def __init__(self, monkeypatch):
        self.db = fake_firestore.install(monkeypatch, ledger,
                                         fake_firestore.Clock(NOW))
        self.db.collection("zillow_config").document("properties").set(
            {"blocked_addresses": list(BLOCKED)})
        self.sent = []
        self.threads = {}

        clock = self.db.clock

        class FakeNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now if tz else clock.now.replace(tzinfo=None)

        monkeypatch.setattr(cron, "datetime", FakeNow)
        monkeypatch.setattr(responder, "dry_run", lambda: False)
        monkeypatch.setattr(responder, "review_gate", lambda *a, **k: (True, ""))
        monkeypatch.setattr(cron.gm, "fetch_thread",
                            lambda t: list(self.threads.get(t, [])))
        monkeypatch.setattr(cron.gm, "is_from_relay",
                            lambda m: m.get("from") == "renter")
        monkeypatch.setattr(cron.gm, "relay_from_thread",
                            lambda msgs: msgs[0]["relay"] if msgs else "")
        monkeypatch.setattr(cron.gm, "send_reply",
                            lambda t, r, b: self.sent.append((t, r, b)))
        monkeypatch.setattr(cron.gm, "modify_labels", lambda *a, **k: None)

    def seed(self, thread_id, *, state, address, name, age, msgs=None, **extra):
        """Write a thread the way the responder does, back-dated by `age`."""
        self.db.clock.now = NOW - age
        ledger.create_thread(thread_id, property_address=address,
                             renter_name=name, relay_email=RELAY, **extra)
        ledger.transition(thread_id, state)
        self.db.clock.now = NOW
        self.threads[thread_id] = list(
            msgs if msgs is not None
            else [{"from": "alex", "relay": RELAY}])

    def state(self, thread_id):
        return self.db.doc(f"zillow_threads/{thread_id}")["state"]

    def thread(self, thread_id):
        return self.db.doc(f"zillow_threads/{thread_id}")


# ----------------------------------------------------------- the windows

def test_the_sweep_windows_are_the_ruling_48h_then_seven_days():
    """One nudge at 48h, close at 7 days (cron's own docstring, and Alex's
    ruling behind it). The behaviour tests below are written relative to
    these constants, so the numbers themselves are pinned here: stretching
    the close window leaves dead leads sitting in a waiting state, shrinking
    the nudge window re-mails renters who are still thinking."""
    assert cron.NUDGE_AFTER_H == 48
    assert cron.CLOSE_AFTER_D == 7


# --------------------------------------------------------- the stale nudge

def test_a_stale_waiting_thread_gets_one_real_nudge(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.ACKED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(hours=60))

    cron._nudge_and_close()

    assert len(w.sent) == 1
    thread_id, relay, body = w.sent[0]
    assert (thread_id, relay) == ("t_shanice", RELAY)
    assert body == T.stale_nudge("Shanice", LIVE_ADDR)
    assert "Hi Shanice," in body
    assert LIVE_ADDR in body
    assert w.thread("t_shanice")["nudged"] is True
    assert w.db.doc("zillow_sends/t_shanice__nudge")["status"] == "sent"


def test_the_nudge_is_once_ever_not_once_per_tick(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.OFFERED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(hours=60))

    cron._nudge_and_close()
    cron._nudge_and_close()
    w.db.clock.advance(hours=25)
    cron._nudge_and_close()

    assert len(w.sent) == 1


def test_a_thread_already_nudged_is_left_alone(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.AWAITING_TIME, address=LIVE_ADDR,
           name="Shanice", age=timedelta(hours=72), nudged=True)

    cron._nudge_and_close()

    assert w.sent == []


def test_a_thread_still_inside_48h_is_not_nudged(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.ACKED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(hours=47))

    cron._nudge_and_close()

    assert w.sent == []
    assert w.state("t_shanice") == ledger.ACKED
    assert "nudged" not in w.thread("t_shanice")


def test_the_sweep_never_talks_over_a_renter_who_already_replied(monkeypatch):
    """The renter may have come back through a path the webhook missed.
    Nudging on top of their own message is the worst possible reply."""
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.OFFERED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(hours=60),
           msgs=[{"from": "alex", "relay": RELAY},
                 {"from": "renter", "relay": RELAY}])

    cron._nudge_and_close()

    assert w.sent == []
    # Left untouched for the reply path to pick up - not nudged, not closed.
    assert w.state("t_shanice") == ledger.OFFERED
    assert "nudged" not in w.thread("t_shanice")


def test_a_failed_nudge_does_not_burn_the_one_nudge(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.ACKED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(hours=60))

    def boom(*a):
        raise RuntimeError("Composio 502 Bad Gateway")

    monkeypatch.setattr(cron.gm, "send_reply", boom)
    cron._nudge_and_close()

    assert "nudged" not in w.thread("t_shanice")
    assert w.db.doc("zillow_sends/t_shanice__nudge")["status"] == "failed"


# ------------------------------------------------- the leased-home guard

def test_a_leased_home_is_closed_out_instead_of_re_advertised(monkeypatch):
    """alondra, 8/4: the sweep had already told her the home was rented, then
    the 48h nudge invited her to tour it again."""
    w = _Wire(monkeypatch)
    w.seed("t_alondra", state=ledger.ACKED, address=LEASED_ADDR,
           name="Alondra", age=timedelta(hours=60))

    cron._nudge_and_close()

    assert w.sent == []
    assert w.state("t_alondra") == ledger.LEASED


def test_the_leased_guard_fires_before_the_48h_clock(monkeypatch):
    """A fresh thread at a leased home is still a thread at a leased home."""
    w = _Wire(monkeypatch)
    w.seed("t_alondra", state=ledger.OFFERED, address=LEASED_ADDR,
           name="Alondra", age=timedelta(hours=2))

    cron._nudge_and_close()

    assert w.sent == []
    assert w.state("t_alondra") == ledger.LEASED


def test_the_guard_matches_on_street_number_and_name_not_substring(monkeypatch):
    """1110 E Redfield Rd is blocked; 11100 is a different house. The
    substring version of this check once blocked the wrong home."""
    w = _Wire(monkeypatch)
    w.seed("t_neighbor", state=ledger.ACKED, name="Devon",
           address="11100 E Redfield Rd, Scottsdale, AZ, 85255",
           age=timedelta(hours=60))

    cron._nudge_and_close()

    assert len(w.sent) == 1
    assert w.state("t_neighbor") == ledger.ACKED


def test_an_unreadable_blocked_list_does_not_stop_the_sweep(monkeypatch):
    """blocked_addresses() falls back to [] on any error, and the sweep must
    carry on rather than stranding every waiting renter."""
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.ACKED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(hours=60))
    monkeypatch.setattr(ledger, "blocked_addresses",
                        lambda: (_ for _ in ()).throw(RuntimeError("firestore down")))

    cron._nudge_and_close()

    assert len(w.sent) == 1


# ----------------------------------------------------------- the 7-day close

def test_a_six_day_old_lead_is_nudged_not_closed(monkeypatch):
    """The far side of the nudge window: still a live lead, still worth one
    email, and the close must not reach back for it."""
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.ACKED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(days=6))

    cron._nudge_and_close()

    assert len(w.sent) == 1
    assert w.state("t_shanice") == ledger.ACKED


def test_a_dead_lead_closes_silently_after_seven_days(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.OFFERED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(days=cron.CLOSE_AFTER_D, hours=1))

    cron._nudge_and_close()

    assert w.sent == []
    doc = w.thread("t_shanice")
    assert doc["state"] == ledger.CLOSED
    assert doc["closed_reason"] == "stale-7d"


def test_alex_owned_threads_are_never_touched(monkeypatch):
    """He may be working the deal off-channel."""
    w = _Wire(monkeypatch)
    w.seed("t_alex", state=ledger.AWAITING_TIME, address=LIVE_ADDR,
           name="Shanice", age=timedelta(days=30), alex_owned=True)

    cron._nudge_and_close()

    assert w.sent == []
    assert w.state("t_alex") == ledger.AWAITING_TIME


def test_booked_and_closed_threads_are_outside_the_sweep(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_booked", state=ledger.BOOKED, address=LIVE_ADDR,
           name="Shanice", age=timedelta(days=30))
    w.seed("t_closed", state=ledger.CLOSED, address=LIVE_ADDR,
           name="Devon", age=timedelta(days=30))

    cron._nudge_and_close()

    assert w.sent == []
    assert w.state("t_booked") == ledger.BOOKED
    assert w.state("t_closed") == ledger.CLOSED


# ------------------------------------------------------- _age_needs_human

def test_needs_human_at_a_leased_home_flips_to_leased_at_any_age(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_alondra", state=ledger.NEEDS_HUMAN, address=LEASED_ADDR,
           name="Alondra", age=timedelta(hours=3))

    cron._age_needs_human()

    doc = w.thread("t_alondra")
    assert doc["state"] == ledger.LEASED
    assert doc["closed_reason"] == "needs-human-at-leased"
    assert w.sent == []


def test_an_unresolved_escalation_closes_after_seven_days(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.NEEDS_HUMAN, address=LIVE_ADDR,
           name="Shanice", age=timedelta(days=cron.CLOSE_AFTER_D, hours=1))

    cron._age_needs_human()

    doc = w.thread("t_shanice")
    assert doc["state"] == ledger.CLOSED
    assert doc["closed_reason"] == "needs-human-stale-7d"


def test_a_fresh_escalation_stays_open_for_a_human(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_shanice", state=ledger.NEEDS_HUMAN, address=LIVE_ADDR,
           name="Shanice", age=timedelta(days=2))

    cron._age_needs_human()

    assert w.state("t_shanice") == ledger.NEEDS_HUMAN


def test_an_alex_owned_escalation_is_never_aged_out(monkeypatch):
    w = _Wire(monkeypatch)
    w.seed("t_alex", state=ledger.NEEDS_HUMAN, address=LIVE_ADDR,
           name="Shanice", age=timedelta(days=40), alex_owned=True)

    cron._age_needs_human()

    assert w.state("t_alex") == ledger.NEEDS_HUMAN
