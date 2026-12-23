"""Voucher questions get Alex's holding line (Alex 2026-12-07).

Alex, 2026-12-06: "it's always 'On that property I need to check with the
owner, I'll have to get back to you.' No matter what.", "that is what my broker
has advised us to say as well". On 12/7 he chose to have the responder send it
on its own instead of pinging him for each one.

First case, 4627 E Night Glow Dr, 2026-12-06: "I would like to schedule a tour.
Will you accept a voucher for this property?" got "Great question! I'm
checking on that for you" plus a Needs-you text, and the line went out by hand
an hour later.

The replay tests drive the real route_message with relay mail in Zillow's own
format (the first-inquiry and reply shapes already pinned in test_extract and
test_natalie_preview_and_declined; the renter's words in the Night Glow message
are the real ones). Only Gmail's network calls, Firestore, the calendar API and
the LLM are replaced, and the thread store is kept in memory so a second
message on the same thread sees what the first one left behind.
"""
import copy
import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

os.environ.setdefault("DRY_RUN", "true")

import pytest  # noqa: E402

import calendar_logic as cal  # noqa: E402
import cron  # noqa: E402
import facts  # noqa: E402
import gmail_client as gm  # noqa: E402
import responder  # noqa: E402
import rules  # noqa: E402
import templates as T  # noqa: E402
from test_book_renter_windows import _cand, _cls, _wire  # noqa: E402

AZ = rules.AZ_TZ

# Alex's words, typed out here on purpose: if anyone rewords the constant in
# facts.py, this file fails.
HOLD = ("On that property I need to check with the owner, I'll have to get "
        "back to you.")
HOLD_ONLY = (
    "Hi {name},\n\n"
    "On that property I need to check with the owner, I'll have to get back "
    "to you.\n\n"
    "Alex Foley\n"
    "Realtor & Property Manager\n"
    "Boundless Real Estate Arizona — Team Leader\n"
    "Powered by Arizona Elite Properties  |  License SA662452000\n"
    "480-815-9313  |  alex@azfoleyhomes.com  |  @alex.e.foley\n"
    "2425 S Stearman Dr, Suite 120, Chandler, AZ 85286")

ADDR = "4627 E Night Glow Dr, Cave Creek, AZ, 85331"
SUBJECT = f"Tasstity is requesting information about {ADDR}"
RELAY_SENDER = "Tasstity H <1a2b3c4d5e@convo.zillow.com>"
ALEX_SENDER = "Alex Foley <alex@azfoleyhomes.com>"

# Nothing next to the holding line may talk about the voucher itself.
_COMMENTARY = re.compile(
    r"voucher|section 8|income|source of|\blaw\b|legal|fair housing|"
    r"discriminat|unfortunately|we (?:do|don't|do not) accept|not accept",
    re.IGNORECASE)


def _first_inquiry_html(said):
    """Zillow's first-inquiry relay shape: the renter's words after 'says:'."""
    return f"""<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN">
<html xmlns="http://www.w3.org/1999/xhtml"><head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8"></meta>
<style>a {{text-decoration: none}}</style></head>
<body bgcolor="#FFFFFF"><img src="https://hotpads.com/t/1ec7c94f" height="0" width="0"></img>
<table cellpadding="0"><tr><td><table><tbody><tr><td style="text-align:center">
<a style="color:#006aff" href="https://zillow.com/r/58y56j72rjw54"><img
src="https://nodes3cdn.hotpads.com/zillow-rental-manager-logo.png" alt="Brand logo"></img></a>
</td></tr><tr><td><div style="font-size:25px">New message</div></td></tr></tbody></table>
<table><tbody><tr><td><div><a style="color:#006aff"
href="https://zillow.com/rental-manager/properties/4ekrkfrk3z20p/find-tenants?ref=inquiry">4627
E Night Glow Dr, Cave Creek, AZ, 85331</a>.</div></td></tr>
<tr><td><div><span style="font-weight:bold">Tasstity H</span> says:</div></td></tr>
<tr><td><div style="color:#2a2a33">{said}</div></td></tr>
<tr><td><a href="https://zillow.com/rental-manager/inbox/4ekrkfrk3z20p/301276737">Reply to
Tasstity</a></td></tr><tr><td><a href="https://zillow.com/rental-manager/applications/">Send
application</a></td></tr><tr><td><div>You can also reply directly to this email</div></td></tr>
<tr><td><div style="font-weight:700">About Tasstity H</div></td></tr>
<tr><td><div>Pets</div><div>No</div></td></tr>
<tr><td><span style="font-weight:bold">Reminder:</span> The federal <a
href="https://zillow.com/r/1k3qsngahv3h3">Fair Housing Act</a> prohibits housing
discrimination.</td></tr>
<tr><td><div>Have questions or need help? Find answers on our <a
href="https://zillow.com/r/3r280kuhv58mt">FAQ page</a>.</div></td></tr>
</tbody></table></td></tr></table></body></html>"""


def _reply_html(said):
    """Zillow's reply relay shape: hidden preview, chrome, RENTER'S MESSAGE."""
    return f"""<!DOCTYPE html><html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8" /><style>a {{text-decoration: none}}</style></head><body>
<table><tr><td width="600"><span style="display: none !important; font-size:1px;">{said[:60]}...</span> <table><tbody><tr><td>
<a href="https://zillow.com/r/5833rjavcask7"><img src="https://zillowstatic.com/logo.png" alt="Zillow Rentals"/></a></td></tr>
<tr><td><div>New message from a renter</div></td></tr></tbody></table>
<table><tbody><tr><td><div>Regarding your listing at:</div></td></tr><tr><td><div>4627 E Night Glow Dr, Cave Creek, AZ 85331</div></td></tr>
<tr><td><a href="https://www.zillow.com/rental-manager/inbox/x">Reply on Zillow</a></td></tr>
<tr><td><div>Some rental inquiries may be scams. If a message asks you to scan a QR code, don&#x27;t respond.</div></td></tr></tbody></table>
<div><table><tbody><tr><td><div>RENTER&#x27;S NAME</div><div>Tasstity H </div></td></tr>
<tr><td><div>RENTER&#x27;S MESSAGE</div><div>{said} </div></td></tr></tbody></table></div>
</td></tr></tbody></table><div style="display:none;max-height:0;overflow:hidden;font-size:0;">00000000-0000-0000-0000-000000000000</div></td></tr></table></body></html>"""


class World:
    """One Zillow thread, replayed. Gmail's thread, the Firestore thread doc
    and the send locks live in memory; everything the service would do to the
    outside world is recorded instead."""

    def __init__(self, monkeypatch, now, classify=None, events=(), doc=None):
        self.now = now
        self.tid = "t-night-glow"
        self.msgs = []            # the Gmail thread, Composio message shape
        self.threads = {}         # zillow_threads
        if doc is not None:
            self.threads[self.tid] = dict(doc)
        self.sent_stages = []     # zillow_sends that reached "sent"
        self.replies = []         # renter-facing emails
        self.to_alex = []         # alert emails + Poke pings (the texts)
        self.labels = []          # (added, removed)
        self.reviewed = []        # templates the review model was shown
        self.created = []         # calendar events
        self.outcomes = []
        self._claimed = set()
        self._n = 0
        world = self

        class FakeNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return world.now.astimezone(tz) if tz else world.now

        def classify_reply(text, last_alex, now_phx, transcript=None):
            for key, cls in (classify or {}).items():
                if key in (text or ""):
                    return copy.deepcopy(cls)
            return _cls("other", [])

        def review(transcript, body, template, now_phx=None):
            world.reviewed.append(template)
            return {"verdict": "send", "reason": ""}

        def claim(message_id, thread_id):
            if message_id in world._claimed:
                return False
            world._claimed.add(message_id)
            return True

        def reserve(thread_id, stage, meta):
            return "already-sent" if stage in world.sent_stages else "acquired"

        def send_reply(thread_id, relay, body):
            world.replies.append(body)
            world.add("alex", body)

        led = responder.ledger
        monkeypatch.setattr(responder, "datetime", FakeNow)
        monkeypatch.setattr(cal, "datetime", FakeNow)
        monkeypatch.setattr(responder, "dry_run", lambda: False)
        monkeypatch.setattr(responder.llm, "classify_reply", classify_reply)
        monkeypatch.setattr(responder.llm, "review_reply", review)
        monkeypatch.setattr(led, "claim_message", claim)
        monkeypatch.setattr(led, "claim_content_hash", lambda t, text: True)
        monkeypatch.setattr(led, "record_message_outcome",
                            lambda mid, out, *a, **k: self.outcomes.append(out))
        monkeypatch.setattr(led, "get_thread",
                            lambda t: copy.deepcopy(self.threads.get(t)))
        monkeypatch.setattr(
            led, "upsert_thread",
            lambda t, **f: self.threads.setdefault(t, {}).update(f))
        monkeypatch.setattr(led, "reserve_send", reserve)
        monkeypatch.setattr(led, "mark_sent",
                            lambda t, s, **k: self.sent_stages.append(s))
        monkeypatch.setattr(led, "mark_failed", lambda *a, **k: None)
        monkeypatch.setattr(led, "set_labels_pending", lambda *a, **k: None)
        monkeypatch.setattr(led, "blocked_addresses", lambda: [])
        monkeypatch.setattr(cal, "list_events", lambda *a, **k: list(events))
        monkeypatch.setattr(cal, "create_showing_event",
                            lambda a, n, s, ag: self.created.append(s) or "evNEW")
        monkeypatch.setattr(responder.gm, "fetch_thread",
                            lambda t: list(self.msgs))
        monkeypatch.setattr(responder.gm, "send_reply", send_reply)
        monkeypatch.setattr(responder.gm, "modify_labels",
                            lambda t, add, rm: self.labels.append((add, rm)))
        monkeypatch.setattr(responder.gm, "alert_email",
                            lambda s, b: self.to_alex.append(s) or True)
        monkeypatch.setattr(responder.gm, "poke_ping",
                            lambda m: self.to_alex.append(m) or True)

    def add(self, who, text, minutes=0):
        """Append a message the way Composio returns it."""
        self._n += 1
        self.now = self.now + timedelta(minutes=minutes)
        renter = who != "alex"
        html = (_first_inquiry_html(text) if who == "renter-first"
                else _reply_html(text) if renter else text)
        mid = f"m{self._n}"
        self.msgs.append({
            "messageId": mid, "threadId": self.tid,
            "sender": RELAY_SENDER if renter else ALEX_SENDER,
            "subject": SUBJECT, "messageText": html,
            "messageTimestamp": self.now.astimezone(timezone.utc).isoformat()})
        return mid

    def deliver(self, mid):
        """The webhook for one renter message, through the real router."""
        return responder.route_message(self.tid, SUBJECT, RELAY_SENDER, mid)

    @property
    def doc(self):
        return self.threads.get(self.tid, {})

    def needs_you(self):
        return [m for m in self.to_alex if "Needs you" in m or "URGENT" in m]


def _showing(start, renter="Tom"):
    return {"id": "evMON", "summary": f"Showing — 4627 E Night Glow Dr with {renter}",
            "location": "4627 E Night Glow Dr, Cave Creek, AZ 85331",
            "description": f"Zillow inquiry.\nInquirers: {renter}.\n"
                           "Agent: Alex Foley (alex@azfoleyhomes.com).",
            "start": {"dateTime": start.isoformat()},
            "end": {"dateTime": (start + timedelta(minutes=30)).isoformat()}}


SUN_314PM = datetime(2026, 12, 6, 15, 14, tzinfo=AZ)   # when she wrote
NIGHT_GLOW_ASK = ("I would like to schedule a tour. Will you accept a voucher "
                  "for this property?")


# ------------------------------------------- the Night Glow thread, replayed

def test_night_glow_first_message_gets_the_line_and_the_tour_offer(monkeypatch):
    """Her real first message, with Monday's 10:00 showing on the calendar the
    way it was that afternoon: ONE email, the holding line first, then the
    usual offer of the showing already there. No "Great question", no text to
    Alex, and the thread is marked so he can find it."""
    w = World(monkeypatch, SUN_314PM,
              events=[_showing(datetime(2026, 12, 7, 10, 0, tzinfo=AZ))])
    mid = w.add("renter-first", NIGHT_GLOW_ASK)
    assert gm.extract_renter_text(w.msgs[0]) == NIGHT_GLOW_ASK

    assert w.deliver(mid) == "sent"

    assert len(w.replies) == 1
    body = w.replies[0]
    assert body.startswith(
        f"Hi Tasstity,\n\n{HOLD}\n\nThanks for reaching out about {ADDR}! "
        "Great timing, we actually have a showing already lined up there on "
        "tomorrow, Monday, December 7, at 10:00 AM (Arizona time).")
    assert body.count(HOLD) == 1
    assert body.endswith(T.SIGNATURE)
    assert "Great question" not in body
    assert not _COMMENTARY.search(body)
    assert w.sent_stages == ["first_reply"]          # still one send per inquiry
    assert w.to_alex == []                           # no Needs-you, no text
    assert w.doc["voucher_hold_sent"] is True
    assert w.doc["voucher_hold_at"] == SUN_314PM
    assert w.doc["state"] == responder.ledger.OFFERED   # not NEEDS_HUMAN
    assert ([responder.NEEDS_REPLY_LABEL], []) in w.labels   # the trace


def test_night_glow_repeat_ask_is_not_answered_twice_it_goes_to_alex(monkeypatch):
    again = "Hi, any update? Do you take the voucher or not?"
    w = World(monkeypatch, SUN_314PM,
              classify={"any update": _cls("question", [], question=again)},
              events=[_showing(datetime(2026, 12, 7, 10, 0, tzinfo=AZ))])
    assert w.deliver(w.add("renter-first", NIGHT_GLOW_ASK)) == "sent"
    assert w.to_alex == []

    mid = w.add("renter", again, minutes=120)
    assert gm.extract_renter_text(w.msgs[-1]) == again
    assert w.deliver(mid) == "no-send:escalated"

    assert len(w.replies) == 1                       # the line went out once
    assert sum(b.count(HOLD) for b in w.replies) == 1
    assert len(w.needs_you()) >= 1                   # escalated as before
    assert any(again[:40] in m for m in w.to_alex)
    assert w.doc["state"] == responder.ledger.NEEDS_HUMAN
    assert ([responder.NEEDS_REPLY_LABEL], []) in w.labels


def test_asked_without_a_question_mark_still_gets_the_line(monkeypatch):
    w = World(monkeypatch, SUN_314PM)
    mid = w.add("renter-first", "do you accept section 8")
    assert w.deliver(mid) == "sent"
    body = w.replies[0]
    assert body.startswith(f"Hi Tasstity,\n\n{HOLD}\n\nThanks for reaching out")
    assert "what day and time works" in body          # the usual tour ask
    assert not _COMMENTARY.search(body)
    assert w.to_alex == [] and w.doc["voucher_hold_sent"] is True


def test_a_voucher_mention_that_asks_nothing_is_left_alone(monkeypatch):
    w = World(monkeypatch, SUN_314PM)
    mid = w.add("renter-first",
                "I have a Section 8 voucher and I would like to schedule a tour.")
    assert w.deliver(mid) == "sent"
    assert HOLD not in w.replies[0]
    assert w.to_alex == [] and "voucher_hold_sent" not in w.doc


# ------------------------------------------- a question in a later reply

MON_9AM = datetime(2026, 12, 7, 9, 0, tzinfo=AZ)


def _open_thread(w, first="I would like to schedule a tour."):
    """A thread the service already answered with the plain tour ask."""
    w.add("renter-first", first)
    w.add("alex", T.availability_ask("Tasstity", ADDR), minutes=1)
    w.threads[w.tid] = {"state": "ACKED", "renter_name": "Tasstity",
                        "property_address": ADDR,
                        "relay_email": "1a2b3c4d5e@convo.zillow.com",
                        "last_reply_template": "availability_ask"}


def test_reply_question_gets_exactly_the_line_and_nothing_else(monkeypatch):
    ask = "Do you accept Section 8?"
    w = World(monkeypatch, MON_9AM,
              classify={"Section 8": _cls("question", [], question=ask)})
    _open_thread(w)
    assert w.deliver(w.add("renter", ask, minutes=30)) == "sent"

    assert w.replies == [HOLD_ONLY.format(name="Tasstity")]   # word for word
    assert w.sent_stages == ["voucher_hold"]
    assert w.reviewed == []            # Alex's own words are not second-guessed
    assert w.to_alex == []
    assert w.doc["state"] == "ACKED"                 # not NEEDS_HUMAN
    assert w.doc["voucher_hold_sent"] is True
    assert ([responder.NEEDS_REPLY_LABEL], []) in w.labels


def test_reply_question_asked_twice_sends_once_then_escalates(monkeypatch):
    ask, again = "Do you accept Section 8?", "Hello? Is Section 8 ok or not?"
    w = World(monkeypatch, MON_9AM, classify={
        "Do you accept": _cls("question", [], question=ask),
        "Hello?": _cls("question", [], question=again)})
    _open_thread(w)
    assert w.deliver(w.add("renter", ask, minutes=30)) == "sent"
    assert w.deliver(w.add("renter", again, minutes=240)) == "no-send:escalated"
    assert w.replies == [HOLD_ONLY.format(name="Tasstity")]
    assert len(w.needs_you()) >= 1


def test_line_alex_sent_by_hand_counts_as_already_sent(monkeypatch):
    """Night Glow as it really stands: the line went out through
    /send-approved on 12/6, so the thread doc carries no flag. A second ask
    must still go to Alex, not get the line again."""
    again = "Did the owner say if the voucher works?"
    w = World(monkeypatch, MON_9AM,
              classify={"owner say": _cls("question", [], question=again)})
    _open_thread(w, first=NIGHT_GLOW_ASK)
    w.add("alex", T.approved_answer("Tasstity", HOLD), minutes=60)
    assert "voucher_hold_sent" not in w.doc
    assert w.deliver(w.add("renter", again, minutes=600)) == "no-send:escalated"
    assert w.replies == []
    assert len(w.needs_you()) >= 1


def test_the_send_lock_refuses_a_second_line_on_the_thread(monkeypatch):
    w = World(monkeypatch, MON_9AM)
    _open_thread(w)
    args = (w.tid, "Tasstity", ADDR, "1a2b3c4d5e@convo.zillow.com")
    assert responder._send_voucher_hold(*args, "m-a") == "sent"
    assert responder._send_voucher_hold(*args, "m-b") == "skipped:already-sent"
    assert w.replies == [HOLD_ONLY.format(name="Tasstity")]


# ------------------------------------------- question + tour in one reply

MIXED = "Can I come see it Wednesday at 11am? Also do you take Section 8?"
MIXED_CLS = _cls("propose_time",
                 [_cand("2026-12-09", "11:00", raw="Wednesday at 11am")],
                 question="do you take Section 8?")


def test_reply_with_a_tour_time_books_it_and_carries_the_line(monkeypatch):
    w = World(monkeypatch, MON_9AM, classify={"Wednesday at 11am": MIXED_CLS})
    _open_thread(w)
    assert w.deliver(w.add("renter", MIXED, minutes=30)) == "sent"

    assert w.created == [datetime(2026, 12, 9, 11, 0, tzinfo=AZ)]   # booked
    assert len(w.replies) == 1                                      # one email
    body = w.replies[0]
    assert body.startswith(f"Hi Tasstity,\n\n{HOLD}\n\nYou're all set! I've "
                           f"got you booked for {ADDR} at:")
    assert "Wednesday, December 9, at 11:00 AM" in body
    assert body.count(HOLD) == 1 and not _COMMENTARY.search(body)
    assert w.needs_you() == []
    assert [m for m in w.to_alex if m.startswith("Booked: Tasstity")]  # FYI stays
    assert w.doc["state"] == responder.ledger.BOOKED
    assert w.doc["voucher_hold_sent"] is True


def test_repeat_ask_inside_a_tour_reply_books_and_pings(monkeypatch):
    w = World(monkeypatch, MON_9AM, classify={"Wednesday at 11am": MIXED_CLS})
    _open_thread(w)
    w.threads[w.tid]["voucher_hold_sent"] = True
    assert w.deliver(w.add("renter", MIXED, minutes=30)) == "sent"
    assert w.created == [datetime(2026, 12, 9, 11, 0, tzinfo=AZ)]
    assert len(w.replies) == 1 and HOLD not in w.replies[0]
    assert any("housing voucher again" in m for m in w.needs_you())


def test_tour_reply_that_sends_nothing_still_delivers_the_line(monkeypatch):
    """Already booked for Wednesday 11:00, "I'll be there Wednesday at 11am"
    is a quiet confirmation. The voucher question in the same message still
    gets its line, on its own."""
    text = "I'll be there Wednesday at 11am. Do you accept vouchers?"
    cls = _cls("propose_time",
               [_cand("2026-12-09", "11:00", raw="Wednesday at 11am")],
               question="Do you accept vouchers?")
    calls = _wire(monkeypatch, MON_9AM, {"be there": cls})
    doc = {"renter_name": "Tasstity", "property_address": ADDR,
           "relay_email": "r@convo.zillow.com", "state": responder.ledger.BOOKED,
           "event_id": "evW",
           "booked_start_iso": datetime(2026, 12, 9, 11, 0, tzinfo=AZ).isoformat()}
    out = responder.handle_reply("t-b", doc, [], text, "m-b")
    assert out == "no-send:booked-confirmation"
    assert calls["replies"] == [HOLD_ONLY.format(name="Tasstity")]
    assert calls["reserved"] == ["voucher_hold"]
    assert calls["nh"] == [] and calls["created"] == []


def test_vague_tour_ask_plus_voucher_question_is_one_email(monkeypatch):
    text = "Could I see it sometime this weekend? Do you accept Section 8?"
    calls = _wire(monkeypatch, MON_9AM, {"this weekend": _cls(
        "vague_time", [], question="Do you accept Section 8?")})
    doc = {"renter_name": "Tasstity", "property_address": ADDR,
           "relay_email": "r@convo.zillow.com", "state": "ACKED"}
    assert responder.handle_reply("t-v", doc, [], text, "m-v") == "sent"
    assert calls["reserved"] == ["reply__m-v"]
    body = calls["replies"][0]
    assert body.startswith(f"Hi Tasstity,\n\n{HOLD}\n\nHappy to get that set up!")
    assert body.count(HOLD) == 1 and not _COMMENTARY.search(body)
    assert calls["nh"] == []
    assert {"voucher_hold_sent": True, "voucher_hold_at": MON_9AM} in calls["upserts"]


def test_yes_to_an_offer_plus_a_voucher_question_gets_both(monkeypatch):
    text = "Yes that works. Do you take housing vouchers?"
    calls = _wire(monkeypatch, MON_9AM, {"Yes that works": _cls(
        "accept_offer", [], question="Do you take housing vouchers?")})
    booked = []
    monkeypatch.setattr(responder, "book_accepted_offer",
                        lambda *a, **k: booked.append(a[0]) or "sent")
    doc = {"renter_name": "Tasstity", "property_address": ADDR,
           "relay_email": "r@convo.zillow.com", "state": "OFFERED",
           "offered_event_id": "evMON", "last_reply_template": "offer_existing",
           "offered_start_iso": datetime(2026, 12, 9, 11, 0, tzinfo=AZ).isoformat()}
    assert responder.handle_reply("t-y", doc, [], text, "m-y") == "sent"
    assert calls["replies"] == [HOLD_ONLY.format(name="Tasstity")]
    assert booked == ["t-y"]                          # the yes still books
    assert calls["nh"] == []


def test_leased_home_keeps_the_old_escalation(monkeypatch):
    ask = "Do you accept Section 8?"
    calls = _wire(monkeypatch, MON_9AM,
                  {"Section 8": _cls("question", [], question=ask)})
    monkeypatch.setattr(responder.ledger, "blocked_addresses",
                        lambda: ["4627 E Night Glow Dr"])
    doc = {"renter_name": "Tasstity", "property_address": ADDR,
           "relay_email": "r@convo.zillow.com", "state": "ACKED"}
    assert responder.handle_reply("t-l", doc, [], ask, "m-l") == "no-send:escalated"
    assert calls["replies"] == [] and len(calls["nh"]) == 1


# ------------------------------------------- the router

@pytest.mark.parametrize("text", [
    NIGHT_GLOW_ASK,
    "Do you accept Section 8?", "do you take section 8", "Is section-8 ok?",
    "Does the owner work with housing vouchers", "Do you accept HUD?",
    "Is housing assistance accepted?", "wondering if you take sec 8",
    "I have a housing choice voucher, can I use it here?",
    "Would rental assistance be allowed", "Do I qualify with Section 8?"])
def test_voucher_questions_are_recognized(text):
    assert facts.is_voucher_question(text), text


@pytest.mark.parametrize("text", [
    "I have a Section 8 voucher and I would like to schedule a tour.",
    "Is there a section of the yard for a dog?", "Can I tour at 8?",
    "What are the requirements to get approved?",
    "Is it still available? https://zillow.com/x?voucher=1"])
def test_statements_and_other_questions_are_not(text):
    assert not facts.is_voucher_question(text), text


def test_voucher_rule_wins_over_the_income_requirements_line():
    # The requirements answer talks about income; a voucher question must
    # never get it.
    assert facts.standing_rule_for("Do I qualify with Section 8?") == "voucher"
    assert facts.standing_rule_for("What are the requirements with a voucher?") == "voucher"
    assert facts.standing_rule_for("What are the requirements to get approved?") == "requirements"
    assert facts.ANSWER_LINES["voucher"] == HOLD == facts.VOUCHER_HOLD_LINE
    assert T.voucher_hold("Tasstity") == HOLD_ONLY.format(name="Tasstity")


def test_the_line_itself_is_never_sent_to_the_review_model(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("Alex's holding line must not be reviewed")
    monkeypatch.setattr(responder.llm, "review_reply", boom)
    assert responder.review_gate("t", "body", "voucher_hold") == (True, "")


# ------------------------------------------- Alex's real answer, afterwards

def _post_send_approved(monkeypatch, w, answer):
    monkeypatch.setattr(responder, "REPROCESS_SECRET", "")
    raw = json.dumps({"thread_id": w.tid, "answer": answer}).encode()
    h = responder.Handler.__new__(responder.Handler)
    h.path = "/send-approved"
    h.headers = {"Content-Length": str(len(raw))}
    h.rfile = io.BytesIO(raw)
    out = []
    h._send = lambda code, text: out.append((code, text))
    h.do_POST()
    return out[0]


def test_alex_can_answer_through_send_approved_after_the_line(monkeypatch):
    """The holding line is the last message on the thread and it came from
    Alex's address. /send-approved used to read that as a hand reply and
    swallow his real answer."""
    ask = "Do you accept Section 8?"
    w = World(monkeypatch, MON_9AM,
              classify={"Section 8": _cls("question", [], question=ask)})
    _open_thread(w)
    assert w.deliver(w.add("renter", ask, minutes=30)) == "sent"
    w.now += timedelta(hours=3)
    answer = "Thanks for your patience. What day works for you to come by?"
    assert _post_send_approved(monkeypatch, w, answer) == (200, "sent")
    assert w.replies[-1] == T.approved_answer("Tasstity", answer)


def test_a_hand_reply_after_the_line_still_blocks_send_approved(monkeypatch):
    ask = "Do you accept Section 8?"
    w = World(monkeypatch, MON_9AM,
              classify={"Section 8": _cls("question", [], question=ask)})
    _open_thread(w)
    assert w.deliver(w.add("renter", ask, minutes=30)) == "sent"
    w.add("alex", "Hi Tasstity, I just heard back from the owner.", minutes=90)
    assert _post_send_approved(monkeypatch, w, "Anything") == (
        200, "skipped:alex-replied-last")
    assert len(w.replies) == 1


# ------------------------------------------- no "just checking in" meanwhile

def _alex_msg(text, at):
    return {"messageId": "a", "sender": ALEX_SENDER, "messageText": text,
            "messageTimestamp": at.astimezone(timezone.utc).isoformat()}


def test_answer_is_owed_until_something_follows_the_line():
    held = datetime(2026, 12, 7, 9, 30, tzinfo=AZ)
    doc = {"voucher_hold_sent": True, "voucher_hold_at": held}
    hold = _alex_msg(T.voucher_hold("Tasstity"), held - timedelta(seconds=2))
    later = _alex_msg("Hi Tasstity, I heard back.", held + timedelta(hours=5))
    assert responder.voucher_answer_owed(doc, [hold])
    assert not responder.voucher_answer_owed(doc, [hold, later])
    assert not responder.voucher_answer_owed({}, [hold])
    # No usable stamp (flag only, or one without a timezone): go by what the
    # last message says, and never raise inside the nudge loop.
    naive = {"voucher_hold_sent": True, "voucher_hold_at": datetime(2026, 12, 7, 9, 30)}
    assert responder.voucher_answer_owed(naive, [hold])
    assert not responder.voucher_answer_owed(naive, [hold, later])
    assert responder.voucher_answer_owed({"voucher_hold_sent": True}, [hold])
    assert not responder.voucher_answer_owed({"voucher_hold_sent": True},
                                             [hold, later])


class _Snap:
    def __init__(self, sid, data):
        self.id, self._d = sid, data

    def to_dict(self):
        return self._d


class _Query:
    def __init__(self, snaps):
        self.snaps = snaps

    def collection(self, name):
        return self

    def where(self, field, op, value):
        keep = (lambda v: v in value) if op == "in" else (lambda v: v == value)
        return _Query([s for s in self.snaps if keep(s.to_dict().get(field))])

    def limit(self, n):
        return self

    def stream(self):
        return iter(self.snaps)


def test_stale_nudge_waits_while_the_voucher_answer_is_owed(monkeypatch):
    now = datetime.now(timezone.utc)
    held = now - timedelta(hours=50)
    base = {"state": "ACKED", "renter_name": "Tasstity",
            "property_address": ADDR, "relay_email": "r@convo.zillow.com",
            "last_action_at": held}
    snaps = [_Snap("t-held", dict(base, voucher_hold_sent=True,
                                  voucher_hold_at=held)),
             _Snap("t-plain", dict(base))]
    thread = [{"messageId": "r", "sender": RELAY_SENDER,
               "messageText": _reply_html("Do you accept Section 8?"),
               "messageTimestamp": (held - timedelta(minutes=1)).isoformat()},
              _alex_msg(T.voucher_hold("Tasstity"), held - timedelta(seconds=2))]
    nudged = []
    monkeypatch.setattr(cron.ledger, "init_db", lambda: _Query(snaps))
    monkeypatch.setattr(cron.ledger, "blocked_addresses", lambda: [])
    monkeypatch.setattr(cron.ledger, "upsert_thread", lambda t, **f: None)
    monkeypatch.setattr(cron.gm, "fetch_thread", lambda t: list(thread))
    monkeypatch.setattr(responder, "send_stage",
                        lambda t, stage, *a, **k: nudged.append((t, stage)) or "sent")
    cron._nudge_and_close()
    assert nudged == [("t-plain", "nudge")]
