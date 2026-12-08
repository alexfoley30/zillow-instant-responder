#!/usr/bin/env python3
"""
Zillow pipeline — SINGLE-WRITER service. v2 (2026-07-28 rebuild).

This service owns EVERY renter-facing send: instant first replies, question
handling, time parsing, booking, confirmations, counters, nudges. The Claude
sweep is a non-sending watchdog that POSTs /reprocess when it finds drift.

Why: duplicates kept recurring because two writers (this service + the sweep)
each re-derived "should I reply?" from non-transactional Gmail state. Now every
send must first win a Firestore create-once lock (ledger.reserve_send); losing
the create means someone else already handled it. No lock, no send. Ever.

Flow per inbound message:
  secret -> extract -> self-send skip -> claim_message (dup delivery gate)
  -> Composio full-thread fetch -> claim_content_hash (Zillow dup-copy gate)
  -> alex_replied_after gate -> route:
       new inquiry  : leased? -> leased reply | consolidate-first -> OE/T1
       known thread : classify (Haiku extracts, code decides) ->
                      fold/book/counter/answer/apply-first/as-is/NEEDS_HUMAN
       legacy thread: reconstruct minimal state, then treat as known
DRY_RUN=true writes zillow_shadow docs instead of sending/labeling/booking.

Env (Render dashboard):
  COMPOSIO_API_KEY, COMPOSIO_CONNECTED_ACCOUNT_ID, COMPOSIO_USER_ID
  AWAITING_RENTER_LABEL_ID, HANDLED_LABEL_ID, NEEDS_REPLY_LABEL_ID
  WEBHOOK_SECRET, PORT
  GOOGLE_APPLICATION_CREDENTIALS=/etc/secrets/firebase-sa.json
  ANTHROPIC_API_KEY, POKE_ENDPOINT, DRY_RUN ("true"/"false")
"""

import contextvars
import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import calendar_logic as cal
import cron
import facts
import gmail_client as gm
import ledger
import llm
import rules
import templates as T
import website_lead

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("zillow-instant")

AZ_TZ = ZoneInfo("America/Phoenix")
PORT = int(os.environ.get("PORT", "8080"))
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
# Auth for the watchdog's /reprocess endpoint (separate from the Composio
# webhook secret so the two can rotate independently).
REPROCESS_SECRET = os.environ.get("REPROCESS_SECRET", "") or WEBHOOK_SECRET
AWAITING_LABEL = os.environ.get("AWAITING_RENTER_LABEL_ID", "Label_1717014254813700027")
HANDLED_LABEL = os.environ.get("HANDLED_LABEL_ID", "Label_6932202305849666189")
NEEDS_REPLY_LABEL = os.environ.get("NEEDS_REPLY_LABEL_ID", "Label_2252577853408309931")


def dry_run() -> bool:
    return os.environ.get("DRY_RUN", "true").strip().lower() != "false"


_CLOSER_RE = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|k|thanks?(?: you)?(?: so much)?(?: a lot)?|"
    r"got it|sounds? good|perfect|great|awesome|cool|no problem|you too|"
    r"will do|appreciate (?:it|you))[,.!\s]*){1,3}$", re.IGNORECASE)

# Within a courtesy closer, these tokens are an actual YES ("Sounds good!"
# answering "say the word and I'll lock it in" IS the word - 8/25 audit:
# the blanket closer override was silently dropping real acceptances of
# live offers, dead-ending renters who believed they were booked).
_AFFIRM_RE = re.compile(
    r"(sounds? good|perfect|great|awesome|will do|works)", re.IGNORECASE)

# Templates that put a live, acceptable offer in front of the renter.
OFFER_TEMPLATES = ("offer_existing", "offer_existing_p2", "offer_existing_snap",
                   "offer_existing_reply", "propose_times", "counter",
                   "counter_existing")
# The ones that offer times WE picked (no showing behind them yet): a bare yes
# right after one of these is a yes to those times.
PROPOSAL_TEMPLATES = ("propose_times", "counter")


def _newer_renter_message_exists(thread_id: str, message_id: str) -> bool:
    """True when a renter message NEWER than the trigger sits on the thread.
    Booking off a stale trigger while the correction sat unread put Alec
    into the exact slot he had refused 30 seconds earlier (2026-08-25:
    'Tomorrow preferably' booked 3:15 while 'I cannot do 3:15pm' was next
    to it). Bookings check this; plain replies do not (Melissa 8/23: the
    trigger message, not the newest, is what gets classified)."""
    try:
        msgs = gm.fetch_thread(thread_id)
    except Exception as e:  # noqa: BLE001 - can't verify: proceed as before
        log.error("newest-check fetch failed %s: %s", thread_id, e)
        return False
    newest = None
    for m in msgs:
        if gm.is_from_relay(m):
            newest = gm.msg_id(m)
    if message_id.startswith("reproc-"):
        # A synthesized /reprocess id never matches a Gmail id, so the raw
        # comparison called every thread-level reprocess "superseded" and
        # blocked the strand-heal path outright (Schneider, 2026-08-30). The
        # reprocess route resolves the newest renter message by construction,
        # so by definition nothing newer exists at classify time.
        return False
    return bool(newest) and newest != message_id


def _offer_is_live(doc, now_az) -> bool:
    """A standing offer the renter could be saying yes to."""
    doc = doc or {}
    if doc.get("state") == ledger.OFFERED:
        return True
    try:
        off = doc.get("offered_start_iso")
        if off and datetime.fromisoformat(off) > now_az:
            return True
    except (ValueError, TypeError):
        pass
    return doc.get("last_reply_template") in OFFER_TEMPLATES

SUBJECT_RE = re.compile(
    r"^(?:Re:\s*)?(?P<name>[A-Za-z][\w'’.-]*)\s+is\s+requesting\s+"
    r"(?:information about|an application for|(?:to|a) tour(?: of)?)\s+"
    r"(?P<address>.+?)\s*$",
    re.IGNORECASE,
)


def parse_subject(subject: str):
    if not subject:
        return None, None
    m = SUBJECT_RE.match(subject.strip())
    if not m:
        return None, None
    return m.group("name").strip(), m.group("address").strip()


# ---------------------------------------------------------------- send core

def _renter_facts(doc: dict, cls: dict = None) -> dict:
    """Cumulative renter scheduling facts for the deterministic validators.
    The freshest full-thread extraction wins; the thread doc carries them
    between messages (2026-08-25, whole-thread reading)."""
    doc, cls = doc or {}, cls or {}
    declined = [f"{d['date']}T{d['time']}"
                for d in cls.get("declined_times") or []
                if d.get("date") and d.get("time")]
    if not declined:
        declined = list(doc.get("declined_slots_iso") or [])
    return {
        "declined_iso": declined,
        "earliest_daily": cls.get("earliest_daily") or doc.get("earliest_daily"),
        "latest_daily": cls.get("latest_daily") or doc.get("latest_daily"),
    }


def gate_code_for(address: str) -> str | None:
    """The community gate code on the property's fact sheet, or None."""
    try:
        return rules.gate_code(ledger.get_facts(rules.addr_slug(address)))
    except Exception as e:  # noqa: BLE001
        log.error("gate code lookup failed %s: %s", address, e)
        return None


def review_gate(thread_id: str, body: str, template: str,
                msgs: list = None) -> tuple:
    """Second look before any renter-facing send (2026-08-25): re-read the
    whole conversation and block a reply that contradicts the renter,
    repeats an earlier send, or answers the wrong thing. FAILS OPEN - the
    deterministic guards still stand when the review can't run. Returns
    (ok, reason)."""
    if template in ("approved_answer", "first_reply_fallback", "voucher_hold"):
        # Alex's own words are never second-guessed (an approved answer, his
        # voucher holding line); the fallback is a fixed thanks + application
        # link with no claim to contradict.
        return True, ""
    try:
        msgs = msgs or gm.fetch_thread(thread_id)
        transcript = gm.thread_transcript(msgs)
    except Exception as e:  # noqa: BLE001
        log.error("review_gate fetch failed %s (sending anyway): %s",
                  thread_id, e)
        return True, ""
    r = llm.review_reply(transcript, body, template)
    if r.get("verdict") == "block":
        reason = r.get("reason") or "review blocked"
        log.warning("REVIEW BLOCKED %s (%s): %s", thread_id, template, reason)
        return False, reason
    return True, ""


# While a renter message is being handled, review blocks are held here instead
# of Poking Alex at once, so the handler can try ONE more time to book or offer
# times on the renter's own day before anyone is pinged (Alex 2026-11-08: "get
# rid of the poke nudge system and just book things"; 13 of 37 renter messages
# in a week ended review-blocked with a Poke and nothing sent). None = no
# handler is listening, escalate straight away (cron reminders, /send-approved).
_HELD_BLOCKS = contextvars.ContextVar("held_review_blocks", default=None)


def _escalate_review_block(thread_id: str, reason: str, template: str):
    held = _HELD_BLOCKS.get()
    if held is not None:
        held.append((thread_id, reason, template))
        return
    doc = ledger.get_thread(thread_id) or {}
    needs_human(thread_id, doc.get("renter_name") or "the renter",
                doc.get("property_address") or "the property",
                f"my reply was held for a second look, please answer: {reason}",
                urgent=True)


def send_stage(thread_id: str, stage_key: str, relay: str, body: str,
               labels_add: list, labels_remove: list, meta: dict,
               trigger_message_id: str = "") -> str:
    """The ONLY function that sends renter email. Wins the Firestore lock or
    does nothing. Returns 'sent' | 'shadowed' | 'skipped:<why>'."""
    if (stage_key.startswith("first_reply") and T.APP_LINK not in body
            and T.SIGNATURE in body):
        # Alex 2026-11-12: "everyone gets an app, and a response, period".
        # propose_times / counter / snap templates had no link.
        body = body.replace(T.SIGNATURE, T.APP_LINE + "\n\n" + T.SIGNATURE, 1)
    meta = dict(meta)
    meta.update({
        "template": meta.get("template", stage_key),
        "body_sha256": ledger.content_hash(body),
        "to_relay": relay,
        "trigger_message_id": trigger_message_id,
    })

    if dry_run():
        ledger.write_shadow(thread_id, stage_key, {
            "would_body": body, "would_labels_add": labels_add,
            "would_labels_remove": labels_remove, **meta,
        })
        log.info("SHADOW %s %s", thread_id, stage_key)
        return "shadowed"

    verdict = ledger.reserve_send(thread_id, stage_key, meta)
    if verdict in ("already-sent", "in-flight"):
        log.info("send_stage skip (%s): %s %s", verdict, thread_id, stage_key)
        return f"skipped:{verdict}"
    if verdict == "recover":
        # Ambiguity resolves against the source of truth: the thread itself.
        msgs = gm.fetch_thread(thread_id)
        if gm.alex_replied_after(msgs, trigger_message_id):
            ledger.mark_sent(thread_id, stage_key, recovered="backfilled-from-gmail")
            return "skipped:recovered-already-sent"
        if not ledger.takeover_send(thread_id, stage_key):
            return "skipped:takeover-lost"

    ok, why = review_gate(thread_id, body, meta.get("template", stage_key))
    if not ok:
        ledger.mark_failed(thread_id, stage_key, f"review-blocked: {why}")
        _escalate_review_block(thread_id, why, meta.get("template", stage_key))
        return "no-send:review-blocked"

    try:
        gm.send_reply(thread_id, relay, body)
    except Exception as e:  # noqa: BLE001
        ledger.mark_failed(thread_id, stage_key, str(e))
        log.error("send failed %s %s: %s", thread_id, stage_key, e)
        return "skipped:send-failed"

    ledger.mark_sent(thread_id, stage_key)
    try:
        ledger.upsert_thread(thread_id, last_reply_template=meta.get("template"))
    except Exception:  # noqa: BLE001 - bookkeeping only, never blocks
        pass

    try:
        if labels_add or labels_remove:
            gm.modify_labels(thread_id, labels_add, labels_remove)
    except Exception as e:  # noqa: BLE001 - label failure NEVER triggers a resend
        log.error("label failed %s %s (queued for retry): %s", thread_id, stage_key, e)
        ledger.set_labels_pending(thread_id, stage_key, labels_add, labels_remove)

    return "sent"


def needs_human(thread_id: str, first_name: str, address: str, last_line: str,
                urgent: bool = False):
    """Escalate: state + needs-you Poke. Rate limit is 1/day/thread EXCEPT
    urgent (same-day / time-sensitive) escalations, which always ping (Alex
    2026-08-24, Makynna: her 5pm-today acceptance was silently swallowed by
    the daily limit)."""
    doc = ledger.get_thread(thread_id) or {}
    last_ping = doc.get("last_needs_human_ping_at")
    ledger.transition(thread_id, ledger.NEEDS_HUMAN)
    if (not urgent and last_ping and
            (datetime.now(AZ_TZ).astimezone(last_ping.tzinfo) - last_ping) < timedelta(days=1)):
        return
    tag = "URGENT same-day: " if urgent else "Needs you: "
    # Plain English, and a NUDGE first line so Poke relays it word for word
    # (Victor 2026-10-27: Poke rewrote "outgoing windows_ask blocked" into
    # "Victor wants to come by ... for the windows", which read like a repair).
    msg = (f'{tag}Zillow renter {first_name}, {address.split(",")[0]}: '
           f'"{(last_line or "")[:160]}". Reply with your answer and I will '
           f'send it to the renter. [zt:{thread_id}]')
    if dry_run():
        ledger.write_shadow(thread_id, f"poke__{ledger.content_hash(msg)}",
                            {"would_poke": msg})
    else:
        # Poke has returned success while delivering nothing (2026-08-23),
        # so every escalation ALSO goes out as email. The rate-limit stamp
        # is written ONLY when at least one channel succeeded (bug-echo
        # 2026-08-27: stamping on double-failure suppressed the retry and
        # the escalation vanished with only Render logs to show for it).
        delivered = False
        try:
            delivered = bool(gm.poke_ping("NUDGE\n" + msg))
        except Exception as e:  # noqa: BLE001
            log.error("poke ping failed: %s", e)
        try:
            delivered = bool(gm.alert_email(
                f"{tag}{first_name} - {address.split(',')[0]}",
                msg + "\n\nSent by the Zillow pipeline (email backup channel; "
                      "Poke delivery is unreliable). Reply to the renter via "
                      "the thread in Gmail, or answer this Needs-you in "
                      "chat.")) or delivered
        except Exception as e:  # noqa: BLE001
            log.error("alert email failed: %s", e)
        if delivered:
            ledger.upsert_thread(
                thread_id, last_needs_human_ping_at=datetime.now(AZ_TZ))
        else:
            log.error("ESCALATION UNDELIVERED on BOTH channels for %s (%s) - "
                      "ping stamp withheld so the next run retries", thread_id,
                      first_name)


# Templates that ask for, or offer, a time. When the review gate blocks one of
# these and the renter gave us a day, a time or a window, the handler tries once
# to book or offer on that day before escalating.
_RETRYABLE_TEMPLATES = ("availability_ask", "windows_ask", "offer_existing",
                        "propose_times")


def _with_block_retry(handler, retry):
    """Run handler() with review blocks held. If it ended review-blocked on a
    scheduling ask, run retry(template) once: it returns a send result, or
    None when the renter gave nothing to book on. Blocks nobody recovered from
    escalate exactly as before; a block inside the retry escalates itself."""
    token = _HELD_BLOCKS.set([])
    try:
        out = handler()
    finally:
        held = _HELD_BLOCKS.get()
        _HELD_BLOCKS.reset(token)
    if not held:
        return out
    retried = None
    if out == "no-send:review-blocked" and len(held) == 1 and \
            held[0][2].startswith(_RETRYABLE_TEMPLATES):
        try:
            retried = retry(held[0][2])
        except Exception as e:  # noqa: BLE001 - a failed retry falls back to the ping
            log.exception("review-block retry crashed on %s: %s", held[0][0], e)
            retried = None
    if retried is not None and (retried in ("sent", "shadowed")
                                or retried.startswith("no-send:")):
        # Sent, or the retry already told Alex itself (its own block, no
        # slots, calendar down).
        log.info("review-block retry on %s: %s", held[0][0], retried)
        return retried
    for thread_id, reason, template in held:
        _escalate_review_block(thread_id, reason, template)
    return out


def _classify_first_message(text: str, now_az):
    """A first message that names a day or a time is read the same way replies
    are (TJ, 2026-11-08, 220 N 22nd Pl #2094: "this Wednesday between 2 and
    5 pm? Or this Friday anytime after 2 pm?" got the generic what-day ask, the
    review blocked it, and he heard nothing). Only an LLM reading is trusted
    here: the regex fallback cannot read windows, and without it the first
    reply stays the plain ask it always was."""
    if not rules.has_schedule_hint(text):
        return None
    try:
        cls = llm.classify_reply(text, "", now_az, transcript=f"RENTER: {text}")
    except Exception as e:  # noqa: BLE001 - never block the instant reply
        log.error("first-message classify failed: %s", e)
        return None
    if not cls or cls.get("_fallback"):
        return None
    return rules.snap_weekday_dates(cls, now_az)


# ---------------------------------------------------------------- new inquiry

def handle_new_inquiry(thread_id: str, first_name: str, address: str,
                       relay: str, renter_text: str, message_id: str) -> str:
    out = _new_inquiry_attempt(thread_id, first_name, address, relay,
                               renter_text, message_id)
    if not (out or "").startswith("no-send:") or out in (
            "no-send:superseded-by-newer-message", "no-send:blocked-address"):
        return out  # sent, or a newer message / leased home owns the reply
    try:
        if rules.is_blocked_address(address, ledger.blocked_addresses()):
            return out
    except Exception as e:  # noqa: BLE001
        log.error("fallback blocked-address check failed %s: %s", thread_id, e)
    # Aaliyah, 2026-11-11 (2701 E Willetta): asked for an application and a
    # tour on Nov 16; the review blocked every reply and she heard nothing for
    # a day. Alex 2026-11-12: "everyone gets an app, and a response, period".
    # Whatever stopped the real reply (and Alex was already pinged for it),
    # the renter still gets thanks + the application link.
    try:
        if not dry_run() and gm.alex_replied_after(gm.fetch_thread(thread_id),
                                                   message_id):
            return out
    except Exception as e:  # noqa: BLE001 - fall through and send
        log.error("fallback reply check failed %s: %s", thread_id, e)
    result = send_stage(thread_id, "first_reply__fallback", relay,
                        T.first_reply_fallback(first_name, address),
                        [AWAITING_LABEL, NEEDS_REPLY_LABEL], [],
                        {"template": "first_reply_fallback"}, message_id)
    log.info("first-reply fallback %s after %s: %s", thread_id, out, result)
    return result if result in ("sent", "shadowed") else out


def _new_inquiry_attempt(thread_id, first_name, address, relay, renter_text,
                         message_id) -> str:
    ctx = {}
    out = _with_block_retry(
        lambda: _handle_new_inquiry(thread_id, first_name, address, relay,
                                    renter_text, message_id, ctx),
        lambda template: _retry_on_their_day(
            thread_id, ctx.get("doc"), first_name, address, relay,
            ctx.get("cls"), renter_text, message_id, ctx.get("now_az"),
            stage="first_reply__retry", lead=ctx.get("lead", "")))
    if ctx.get("voucher") and out in ("sent", "shadowed"):
        # Every first reply built with this lead carries the holding line.
        _note_voucher_hold(thread_id, first_name, address)
    return out


def _handle_new_inquiry(thread_id, first_name, address, relay, renter_text,
                        message_id, ctx) -> str:
    if rules.is_blocked_address(address, ledger.blocked_addresses()):
        ledger.create_thread(thread_id, state=ledger.LEASED, renter_name=first_name,
                             property_address=address, relay_email=relay)
        return send_stage(thread_id, "leased", relay,
                          T.leased_reply(first_name, address),
                          [HANDLED_LABEL], [], {"template": "leased"}, message_id)

    # ONE send per inquiry, always (shadow soak 7/30-8/1 caught the double:
    # first_reply + a separate standing-rule email 68ms apart on 8 threads).
    # A matched standing rule answers INLINE in the first reply; an unmatched
    # question gets the ack line INLINE + a needs-you escalation. URL query
    # strings carry "?" so strip links before question detection.
    clean = re.sub(r"https?://\S+", "", renter_text or "")
    has_q = "?" in clean
    rule = facts.standing_rule_for(renter_text) if has_q else None
    if facts.is_voucher_question(clean):
        # Alex's holding line leads the reply, the tour ask follows as usual,
        # and nobody is pinged (2026-12-07). Asked without a "?" counts too.
        rule = "voucher"
    answer = facts.ANSWER_LINES.get(rule) if rule else None

    now_az = datetime.now(AZ_TZ)
    cls = _classify_first_message(clean, now_az)
    ack = has_q and not answer
    if ack and cls is not None and not cls.get("question_text"):
        ack = False  # the only "?" was the tour ask itself ("free Wednesday?")
    lead = T._lead_block(ack, answer)
    doc = {"renter_name": first_name, "property_address": address,
           "relay_email": relay}
    ctx.update(cls=cls, now_az=now_az, lead=lead, doc=doc,
               voucher=(rule == "voucher"))

    def _finish(result):
        if ack and result in ("sent", "shadowed"):
            try:
                if not dry_run():
                    gm.modify_labels(thread_id, [NEEDS_REPLY_LABEL], [])
            except Exception as e:  # noqa: BLE001
                log.error("needs-reply label failed: %s", e)
            needs_human(thread_id, first_name, address, renter_text[:120])
        return result

    # A specific time or a day+window books now, through the same path a
    # reply takes (validate_slot, Alex then Jace then Rhett for their own
    # time, fold into a same-house showing, event before the email). A bare
    # day gets real open times on that day.
    if cls is not None:
        named = rules.named_tour_dates(cls, clean, now_az)
        if _expand_candidates(cls, now_az) or named:
            ledger.create_thread(
                thread_id, state=ledger.ACKED, renter_name=first_name,
                property_address=address, relay_email=relay,
                has_open_question=ack)
            out = _retry_on_their_day(thread_id, doc, first_name, address,
                                      relay, cls, clean, message_id, now_az,
                                      stage="first_reply", lead=lead)
            # Calendar down or a fully booked week: the plain first reply
            # still goes out below rather than leaving a new lead in silence.
            if out is not None and out not in ("no-send:calendar-error",
                                               "no-send:needs-human"):
                return _finish(out)

    existing = None
    try:
        existing = cal.find_existing_showing(address)
    except Exception as e:  # noqa: BLE001 - never block the instant reply
        log.error("consolidate-first lookup failed: %s", e)

    if existing:
        body = T.offer_existing(first_name, address, existing["when_human"],
                                ack=ack, answer=answer)
        state, template = ledger.OFFERED, "offer_existing"
        offered_iso = existing["start_az"].isoformat()
        offered_event = existing["event"].get("id", "")
    else:
        day = rules.named_day_without_time(clean)
        body = T.availability_ask(first_name, address, ack=ack, answer=answer,
                                  day=day)
        state, template = ledger.ACKED, "availability_ask"
        if day:
            template += "+named_day"
        offered_iso, offered_event = None, ""

    if answer:
        template += f"+{rule}"

    ledger.create_thread(
        thread_id, state=state, renter_name=first_name, property_address=address,
        relay_email=relay, has_open_question=ack,
        offered_start_iso=offered_iso, offered_event_id=offered_event)

    labels = [AWAITING_LABEL] + ([NEEDS_REPLY_LABEL] if ack else [])
    result = send_stage(thread_id, "first_reply", relay, body, labels, [],
                        {"template": template}, message_id)
    if ack and result in ("sent", "shadowed"):
        # We promised a follow-up in the ack line - Alex must supply it.
        needs_human(thread_id, first_name, address, renter_text[:120])
    return result


# ---------------------------------------------------------------- questions

def route_question(thread_id: str, first_name: str, address: str, relay: str,
                   question_text: str, message_id: str) -> str:
    rule = facts.standing_rule_for(question_text)
    body = None
    if rule == "floor_plan":
        body = T.floor_plan_reply(first_name)
    elif rule == "as_is":
        body = T.as_is_reply(first_name)
    elif rule == "appliances":
        body = T.fact_answer(first_name, facts.APPLIANCES_LINE)
    elif rule == "requirements":
        body = T.fact_answer(first_name, facts.REQUIREMENTS_LINE)
    elif rule == "virtual_tour":
        body = T.fact_answer(first_name, facts.VIRTUAL_TOUR_LINE)
    elif rule == "fair_housing":
        body = T.fair_housing_steer(first_name)
    elif rule == "move_in_now":
        body = T.fact_answer(first_name, facts.MOVE_IN_NOW_LINE)
    elif rule == "apply_first":
        return handle_negotiation(thread_id, first_name, relay, message_id)

    if body:
        return send_stage(thread_id, f"reply__{message_id}", relay, body,
                          [AWAITING_LABEL], [NEEDS_REPLY_LABEL],
                          {"template": f"standing:{rule}"}, message_id)

    # A "voucher" rule lands here on purpose: the first ask on a thread was
    # answered with the holding line before this function ran (_handle_reply),
    # so a voucher question that reaches it is a repeat and goes to Alex.
    # No standing rule: send NOTHING. The old "Great question! let me check"
    # ack meant every unknown question cost the renter two emails (Alex,
    # 8/5: "follow-up slop"). Escalate silently; Alex answers once via Poke
    # (/send-approved) or Gmail, and that one real answer is the whole thread.
    try:
        gm.modify_labels(thread_id, [NEEDS_REPLY_LABEL], [])
    except Exception as e:  # noqa: BLE001
        log.error("needs-reply label failed: %s", e)
    needs_human(thread_id, first_name, address, question_text)
    return "no-send:escalated"


def handle_negotiation(thread_id: str, first_name: str, relay: str,
                       message_id: str) -> str:
    doc = ledger.get_thread(thread_id) or {}
    if doc.get("negotiation_acked"):
        log.info("negotiation already acked on %s - silent", thread_id)
        return "skipped:one-ack-ever"
    result = send_stage(thread_id, "negotiation_ack", relay,
                        T.apply_first(first_name), [AWAITING_LABEL], [],
                        {"template": "apply_first"}, message_id)
    if result in ("sent", "shadowed"):
        ledger.upsert_thread(thread_id, negotiation_acked=True)
    return result


# ------------------------------------------------- housing voucher questions
# Alex 2026-12-06: "it's always 'On that property I need to check with the
# owner, I'll have to get back to you.' No matter what." (broker-approved).
# 2026-12-07: the service sends that line itself, ONCE per thread, with no
# Needs-you text. A repeat ask is never answered with the same line again; it
# goes to Alex the way any open question does.

VOUCHER_STAGE = "voucher_hold"   # one send doc per thread: the create-once lock


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u2019", "'")).strip().lower()


def _voucher_hold_already_sent(doc, msgs) -> bool:
    """Has this thread already been told the holding line? The thread doc
    says so, and so does the thread itself: a line Alex sent by hand (Night
    Glow, 2026-12-06, through /send-approved) left no flag behind."""
    if (doc or {}).get("voucher_hold_sent"):
        return True
    line = _squash(facts.VOUCHER_HOLD_LINE)
    return any(gm.is_from_alex(m) and line in _squash(gm.msg_body(m))
               for m in msgs or [])


def _voucher_ask(doc, msgs, cls, renter_text, address):
    """'first' | 'repeat' | None for a renter's reply. A question the
    classifier pulled out that mentions a voucher counts, and so does a
    message that reads as a voucher question on its own."""
    question = (cls or {}).get("question_text") or ""
    if not (facts.mentions_voucher(question)
            or facts.is_voucher_question(renter_text)):
        return None
    try:
        if rules.is_blocked_address(address, ledger.blocked_addresses()):
            return None   # a leased home: the usual paths hand it to Alex
    except Exception as e:  # noqa: BLE001 - never let the check crash a reply
        log.error("voucher blocked-address check failed: %s", e)
    return "repeat" if _voucher_hold_already_sent(doc, msgs) else "first"


def _note_voucher_hold(thread_id, first_name, address, label=True):
    """The holding line went out. Leave the trace Alex works from: a log
    line, two fields on the thread doc, and the zillow/needs-reply label (he
    still owes the renter the real answer). Never a text."""
    log.info("VOUCHER HOLD sent %s (%s, %s): holding line only, no ping; "
             "Alex owes the answer once he has checked with the owner",
             thread_id, first_name, (address or "").split(",")[0])
    try:
        ledger.upsert_thread(thread_id, voucher_hold_sent=True,
                             voucher_hold_at=datetime.now(AZ_TZ))
    except Exception as e:  # noqa: BLE001 - the send lock + thread scan still guard
        log.error("voucher hold flag failed %s: %s", thread_id, e)
    if label and not dry_run():
        try:
            gm.modify_labels(thread_id, [NEEDS_REPLY_LABEL], [])
        except Exception as e:  # noqa: BLE001
            log.error("voucher needs-reply label failed %s: %s", thread_id, e)


def _send_voucher_hold(thread_id, first_name, address, relay, message_id) -> str:
    """The holding line as its own reply: greeting, Alex's words, signature.
    The fixed stage key means a second attempt on the thread loses the send
    lock, whatever the caller thought."""
    result = send_stage(thread_id, VOUCHER_STAGE, relay,
                        T.voucher_hold(first_name), [NEEDS_REPLY_LABEL], [],
                        {"template": "voucher_hold"}, message_id)
    if result in ("sent", "shadowed"):
        _note_voucher_hold(thread_id, first_name, address, label=False)
    return result


# Scheduling outcomes after which the holding line is NOT sent on its own: a
# newer renter message owns the reply, the home is leased, or the reply was
# held for Alex (he is reading the thread either way).
_VOUCHER_NO_FALLBACK = ("no-send:superseded-by-newer-message",
                        "no-send:blocked-address", "no-send:review-blocked")


def _settle_voucher_lead(thread_id, ctx, message_id, out):
    """A reply that asked a voucher question AND for a tour gets ONE email:
    the holding line in front of the scheduling reply. Record it when that
    email went out; when the scheduling side sent nothing (already booked, no
    open times), the line still goes, on its own."""
    if out in ("sent", "shadowed"):
        _note_voucher_hold(thread_id, ctx.get("first_name"), ctx.get("address"))
    elif (out or "").startswith("no-send:") and out not in _VOUCHER_NO_FALLBACK:
        held = _send_voucher_hold(thread_id, ctx.get("first_name"),
                                  ctx.get("address"), ctx.get("relay"),
                                  message_id)
        log.info("voucher hold on its own after %s on %s: %s", out,
                 thread_id, held)
    return out


def voucher_answer_owed(doc, msgs) -> bool:
    """True while the holding line is the last thing our side said: the
    renter is waiting on Alex, so a "just checking back in" nudge would read
    wrong (cron). Anything sent after the hold, by Alex or the service, ends
    it."""
    doc = doc or {}
    if not doc.get("voucher_hold_sent"):
        return False
    last = next((m for m in reversed(msgs or []) if gm.is_from_alex(m)), None)
    if last is None:
        return True
    held_at, sent_at = doc.get("voucher_hold_at"), gm.msg_time(last)
    try:
        if held_at is not None and sent_at is not None:
            # The stamp is written just after the send; two minutes covers
            # the booking confirmation that can follow it in the same pass.
            return sent_at <= held_at + timedelta(minutes=2)
    except TypeError:  # a timestamp with no timezone: go by the text instead
        pass
    return _squash(facts.VOUCHER_HOLD_LINE) in _squash(gm.msg_body(last))


def _last_own_word_at(doc):
    """When the SERVICE last spoke for Alex in a way that waits on him: the
    needs-you ping or the voucher holding line. /send-approved treats an Alex
    message newer than this as a hand reply."""
    ping_at = (doc or {}).get("last_needs_human_ping_at")
    held_at = (doc or {}).get("voucher_hold_at")
    if ping_at is None or held_at is None:
        return ping_at if held_at is None else held_at
    try:
        return max(ping_at, held_at)
    except TypeError:  # mixed timezone-aware and naive stamps
        return ping_at


# ---------------------------------------------------------------- reply path

def blocked_booking_guard(thread_id: str, first_name: str, address: str,
                          intent: str) -> bool:
    """A renter on an existing thread asks to tour a leased/blocked home.

    The blocked list only ever gated NEW inquiries (UNFORGET S10): after a
    lease-out, toured renters stay BOOKED on purpose - one of them is usually
    the applicant - so a reply proposing a re-visit could still book a showing
    at a home that is gone. Escalate, never auto-answer: the applicant may be
    the one writing, and "this home has been rented" is the wrong email for
    them. True = caller must stop without booking or sending."""
    # vague_time added 2026-11-04: "can I see it this weekend?" on a leased home
    # used to get real times offered (the guard sat only on the exact-time paths).
    if intent not in ("accept_offer", "propose_time", "vague_time"):
        return False
    try:
        blocked = rules.is_blocked_address(address, ledger.blocked_addresses())
    except Exception as e:  # noqa: BLE001 - never let the guard itself crash a reply
        log.error("blocked-address lookup failed %s: %s", thread_id, e)
        return False
    if not blocked:
        return False
    needs_human(thread_id, first_name, address,
                "wants a showing at a leased/blocked home - not booked; "
                "reply by hand (could be the applicant)")
    return True


def handle_reply(thread_id: str, doc: dict, msgs: list, renter_text: str,
                 message_id: str) -> str:
    ctx = {}

    def _retry(template):
        if not ctx.get("relay"):
            return None
        return _retry_on_their_day(
            thread_id, doc, ctx["first_name"], ctx["address"], ctx["relay"],
            ctx.get("cls"), renter_text, message_id, ctx.get("now_az"),
            stage=f"reply__{message_id}__retry", msgs=msgs,
            lead=ctx.get("voucher_lead", ""))

    out = _with_block_retry(
        lambda: _handle_reply(thread_id, doc, msgs, renter_text, message_id,
                              ctx),
        _retry)
    if ctx.get("voucher_lead"):
        out = _settle_voucher_lead(thread_id, ctx, message_id, out)
    return out


def _handle_reply(thread_id, doc, msgs, renter_text, message_id, ctx) -> str:
    first_name = doc.get("renter_name") or "there"
    address = doc.get("property_address") or ""
    relay = gm.relay_from_thread(msgs) or doc.get("relay_email") or ""
    if not relay:
        return "error-no-relay"
    if doc.get("alex_owned"):
        return handle_alex_owned_reply(thread_id, doc, msgs, renter_text,
                                       message_id)

    last_alex = next((gm.msg_body(m) for m in reversed(msgs) if gm.is_from_alex(m)), "")
    now_az = datetime.now(AZ_TZ)
    cls = rules.snap_weekday_dates(
        llm.classify_reply(renter_text, last_alex, now_az,
                           transcript=gm.thread_transcript(msgs)), now_az)
    ctx.update(first_name=first_name, address=address, relay=relay, cls=cls,
               now_az=now_az)
    ledger.record_message_outcome(message_id, "classified", cls)
    if not cls.get("_fallback"):
        # Persist the whole-thread renter facts; each LLM pass re-derives
        # them from the full conversation, so replace, don't merge. The
        # regex fallback extracts none and must not wipe stored ones.
        try:
            ledger.upsert_thread(
                thread_id,
                constraints=cls.get("constraints") or [],
                earliest_daily=cls.get("earliest_daily"),
                latest_daily=cls.get("latest_daily"),
                declined_slots_iso=[
                    f"{d['date']}T{d['time']}"
                    for d in cls.get("declined_times") or []
                    if d.get("date") and d.get("time")])
        except Exception as e:  # noqa: BLE001 - bookkeeping, never blocks
            log.error("renter-facts persist failed %s: %s", thread_id, e)
    intent = cls["intent"]
    # Deterministic closer handling (Alec 2026-08-23 + audit 2026-08-25).
    # No live offer: courtesy text can close a loop but never book, cancel,
    # or negotiate (Alec: "Okay thank you" on a stale thread booked him into
    # a stranger's showing). WITH a live offer standing, an affirmative
    # closer ("Sounds good!") is the acceptance our own template asked for,
    # and a bare "okay thanks" is ambiguous - a human decides, urgently,
    # instead of the thread dying in silence.
    # Jericka, 2026-11-12 (2701 E Willetta): offered Saturday 11:00, she wrote
    # "Sounds good!", the classifier called it benign_closer, and the old
    # check skipped benign_closer entirely, so she was never booked. An
    # affirmative closer to a live offer is a yes whatever the label; a
    # booked thread's "perfect, thanks" stays a closer.
    affirm_live = (intent == "benign_closer" and doc.get("state") != ledger.BOOKED
                   and _CLOSER_RE.match(renter_text or "")
                   and _AFFIRM_RE.search(renter_text or "")
                   and _offer_is_live(doc, now_az))
    if affirm_live or (_CLOSER_RE.match(renter_text or "")
                       and intent not in ("benign_closer",)):
        if _offer_is_live(doc, now_az):
            if _AFFIRM_RE.search(renter_text or ""):
                log.info("closer affirm w/ live offer %s: %r -> accept_offer",
                         thread_id, renter_text[:40])
                intent = "accept_offer"
            else:
                log.info("closer ambiguous w/ live offer %s: %r -> human",
                         thread_id, renter_text[:40])
                needs_human(thread_id, first_name, address,
                            f"courtesy reply while an offer stands - did they "
                            f"accept? {renter_text[:60]}", urgent=True)
                return "no-send:closer-ambiguous"
        else:
            log.info("closer override %s: %r was %s", thread_id,
                     renter_text[:40], intent)
            intent = "benign_closer"
    log.info("reply %s intent=%s%s", thread_id, intent,
             " (regex-fallback)" if cls.get("_fallback") else "")

    state = doc.get("state", ledger.AWAITING_TIME)

    if intent == "cancellation":
        # "Cancellation" only means something when a showing exists. Without a
        # booking it is a decline ("will only be there 3 mos - thnx"), and the
        # reschedule ask reads tone-deaf - first live send 2026-08-04 (Kathy).
        if not doc.get("event_id") and state != ledger.BOOKED:
            try:
                gm.modify_labels(thread_id, [HANDLED_LABEL], [AWAITING_LABEL])
            except Exception as e:  # noqa: BLE001
                log.error("decline relabel failed: %s", e)
            ledger.transition(thread_id, ledger.CLOSED)
            return "no-send:decline"
        return handle_cancellation(thread_id, doc, first_name, relay,
                                   message_id, cls=cls, address=address)

    if state == ledger.LEASED:
        return "skipped:leased-thread"

    if intent == "benign_closer":
        try:
            if not dry_run():
                gm.modify_labels(thread_id, [HANDLED_LABEL], [AWAITING_LABEL])
        except Exception as e:  # noqa: BLE001
            log.error("benign relabel failed: %s", e)
        return "no-send:benign"

    # Housing voucher / Section 8 question: Alex's holding line, once per
    # thread, no ping (2026-12-07). With a tour ask in the same message the
    # line leads the scheduling reply, so the renter still gets ONE email and
    # the showing flow runs exactly as it would without the question. Asked
    # again after the line went out, it is never repeated: a plain question
    # falls through to route_question and escalates as before, and a repeat
    # tucked into a scheduling message pings Alex too.
    voucher = _voucher_ask(doc, msgs, cls, renter_text, address)
    if voucher == "repeat" and intent not in ("question", "other"):
        needs_human(thread_id, first_name, address,
                    "asked about a housing voucher again (holding line "
                    "already sent): "
                    f"{(cls.get('question_text') or renter_text)[:80]}")
    elif voucher == "first":
        if intent in ("propose_time", "vague_time"):
            ctx["voucher_lead"] = facts.VOUCHER_HOLD_LINE + "\n\n"
        else:
            held = _send_voucher_hold(thread_id, first_name, address, relay,
                                      message_id)
            if intent not in ("accept_offer", "applied"):
                return held
    lead = ctx.get("voucher_lead", "")

    if intent == "negotiation":
        return handle_negotiation(thread_id, first_name, relay, message_id)

    if intent == "modification_request":
        return send_stage(thread_id, f"reply__{message_id}", relay,
                          T.as_is_reply(first_name), [AWAITING_LABEL], [],
                          {"template": "as_is"}, message_id)

    if intent == "question":
        return route_question(thread_id, first_name, address, relay,
                              cls.get("question_text") or renter_text, message_id)

    if intent == "applied":
        needs_human(thread_id, first_name, address, "submitted an application")
        return "no-send:applied"

    if blocked_booking_guard(thread_id, first_name, address, intent):
        return "no-send:blocked-address"

    if intent == "accept_offer":
        # A yes to the tour they are ALREADY booked for ("Yes we will be
        # there" to the 3-hour reminder) is a confirmation, never a booking.
        # Checked first: a booked thread still carries the offer it was booked
        # from, so it read as a live offer below (Tom, 2026-12-07, Night Glow:
        # booked 10:00, said yes at 8:16, and the reply drafted put him in the
        # 11:00 showing).
        if _confirms_booking(doc, cls, renter_text, now_az, msgs, message_id):
            return _quiet_confirmation(thread_id)
        # A yes only books against a LIVE offer (Alec 2026-08-23: week-stale
        # BOOKED thread + courtesy text booked him into Jessica's showing).
        if _offer_is_live(doc, now_az):
            # WHICH offer is the yes for? Before 2026-12-07 any recorded
            # offered showing won, whatever the renter said and however old
            # it was. Three Night Glow renters got a confirmation drafted for
            # a time they never agreed to (the review gate held all three).
            named = _named_slots(cls, now_az)
            proposed = _future_proposals(doc, now_az)
            offered = _offered_start(doc)
            hit = next((p for p in proposed
                        if any(_same_slot(n, p) for n in named)), None)
            if named and not hit and not any(_same_slot(n, offered)
                                             for n in named):
                # They named a day and time that is not what we offered
                # (Tara 12/5: offered the 10:00 showing, "Let's do 11:00 am
                # Monday"). Book what they said.
                return _book_named_time(thread_id, doc, first_name, address,
                                        relay, cls, named, message_id, now_az)
            if hit or not doc.get("offered_event_id") or (not named and (
                    doc.get("last_reply_template") in PROPOSAL_TEMPLATES
                    or (offered is not None and offered <= now_az))):
                # Proposal-backed offer (propose_times / counter): the yes
                # books the proposed slot itself through the full validated
                # path - agent pick, event creation, urgent same-day ping.
                # Times we proposed AFTER an older showing offer are the live
                # offer, and so are any we proposed once that showing has
                # come and gone (Ashley 12/7: "Let's do tomorrow at 12!" to
                # Tuesday 12:00 / 12:30 was drafted as Thursday 10:30).
                pick = hit or _pick_proposed_slot(doc, cls, renter_text, now_az)
                if pick:
                    cls_slot = dict(cls)
                    cls_slot["time_candidates"] = [{
                        "date": pick.date().isoformat(),
                        "time": pick.strftime("%H:%M"),
                        "after": None, "before": None,
                        "raw": "accepted proposed slot"}]
                    return book_proposed_time(thread_id, doc, first_name,
                                              address, relay, cls_slot,
                                              message_id, now_az)
            return book_accepted_offer(thread_id, doc, first_name, address,
                                       relay, message_id)
        # U83: no offer WE armed - but Alex may have typed one himself.
        hand = _hand_offer_slot(msgs, message_id, now_az)
        if hand:
            return _book_hand_offer(thread_id, doc, first_name, address, relay,
                                    cls, hand, message_id, now_az)
        needs_human(thread_id, first_name, address,
                    f"sounded like a yes but no live offer stands: {renter_text[:60]}",
                    urgent=True)
        return "no-send:accept-no-live-offer"

    # U83: "I will be there at 6pm today" on a thread already booked for 6pm
    # today names the booked time; it is a confirmation, not a new booking.
    if intent == "propose_time" and _confirms_booking(
            doc, cls, renter_text, now_az, msgs, message_id, need_time=True):
        return _quiet_confirmation(thread_id)

    # A day with a window ("Wednesday between 2 and 5", "Friday after 2") is a
    # time the renter can make: book the earliest valid slot in it instead of
    # asking again (Alex 2026-11-08: "just book things").
    if intent == "propose_time" or (intent == "vague_time" and any(
            i["kind"] == "window" for i in _expand_candidates(cls, now_az))):
        return book_proposed_time(thread_id, doc, first_name, address, relay,
                                  cls, message_id, now_az, lead=lead)

    if intent == "vague_time":
        # CONSOLIDATE FIRST applies to vague replies too (2026-08-22, Jamie/
        # Redfield: "Are you available today?" got windows-ask while two
        # same-day showings sat on the calendar). Offer existing exact times;
        # windows-ask only when the calendar has nothing to offer.
        slots = []
        try:
            slots = cal.find_existing_showings(address) if address else []
        except Exception as e:  # noqa: BLE001
            log.error("vague-time consolidate lookup failed for %s: %s",
                      thread_id, e)
        if (doc or {}).get("last_reply_template") in OFFER_TEMPLATES:
            slots = []  # consolidate ONCE: they already saw an offer -
            # falling through gives concrete alternatives instead of the
            # same slot again (Alec 2026-08-25).
        if slots:
            when_h = slots[0]["when_human"]
            if len(slots) > 1:
                second = slots[1]
                if second["start_az"].date() == slots[0]["start_az"].date():
                    when_h += f" or at {second['start_az'].strftime('%-I:%M %p')}"
                else:
                    when_h += f" or {second['when_human']}"
            result = send_stage(thread_id, f"reply__{message_id}", relay,
                              _with_lead(T.offer_existing_reply(first_name,
                                                                when_h), lead),
                              [AWAITING_LABEL], [],
                              {"template": "offer_existing_reply"}, message_id)
            if result == "sent":
                ledger.transition(
                    thread_id, ledger.OFFERED,
                    offered_start_iso=slots[0]["start_az"].isoformat(),
                    offered_event_id=slots[0]["event"].get("id", ""))
            return result
        # NEVER the same email twice (Alex 2026-08-23, Melissa: two identical
        # windows-asks in a row read robotic). And a flexible same-day renter
        # ("anytime today") gets concrete times, not a menu - or a needs-you
        # ping when today is unbookable.
        flexible = bool(re.search(
            r"any ?time|whenever|flexible|as soon as|asap|see someone today",
            renter_text or "", re.IGNORECASE))
        repeat = (doc or {}).get("last_reply_template") == "windows_ask"
        wants_today = bool(cls.get("wants_same_day"))
        # A renter who named a day gets real times on that day, never the
        # week's windows (Victor 2026-10-27: "check it out tomorrow" got a
        # windows-ask, the review blocked it, and he waited all night).
        named_dates = rules.named_tour_dates(cls, renter_text, now_az)
        if flexible or repeat or wants_today or named_dates:
            result = _offer_times(thread_id, doc, first_name, address, relay,
                                  cls, renter_text, message_id, now_az,
                                  named_dates, wants_today=wants_today,
                                  consolidate=False, lead=lead)
            if result is not None:
                return result
            needs_human(thread_id, first_name, address,
                        f"flexible renter, no valid slots to offer: {renter_text[:60]}")
            return "no-send:needs-human"
        return send_stage(thread_id, f"reply__{message_id}", relay,
                          _with_lead(T.windows_ask(first_name), lead),
                          [AWAITING_LABEL], [],
                          {"template": "windows_ask"}, message_id)

    # other / unparseable: fail safe, never guess.
    needs_human(thread_id, first_name, address, renter_text[:120])
    return "no-send:needs-human"


# ------------------------------------------------- U83: Alex's own offers

def _alex_before_reply(msgs, message_id):
    """The message from Alex the renter is answering: his last one before the
    trigger, with nothing from the renter in between. Returns (text, sent_at)
    or (None, None)."""
    msgs = list(msgs or [])
    idx = next((i for i, m in enumerate(msgs) if gm.msg_id(m) == message_id),
               None)
    if idx is None:  # a /reprocess id: the newest renter message is the trigger
        idx = max((i for i, m in enumerate(msgs) if gm.is_from_relay(m)),
                  default=None)
    if idx is None:
        return None, None
    for m in reversed(msgs[:idx]):
        if gm.is_from_relay(m):
            return None, None    # the renter spoke after Alex's last message
        if gm.is_from_alex(m):
            return gm.msg_body(m), gm.msg_time(m)
    return None, None


def _hand_offer_slot(msgs, message_id, now_az):
    """The day + time Alex typed to this renter himself in the message they
    are answering. None when there is no such message, it has no single clear
    day and time (rules.hand_offer_slot), or the time has passed.

    U83, 2026-11-20 (2701 E Willetta): Jace got sick, Alex offered Jose and
    Emilsa "tomorrow at 10" by hand, both said yes, and both were held as
    "no live offer stands" because only offers the service sent were armed."""
    text, sent_at = _alex_before_reply(msgs, message_id)
    slot = rules.hand_offer_slot(text, sent_at) if text else None
    return slot if slot and slot > now_az else None


def _confirms_booking(doc, cls, renter_text, now_az, msgs, message_id,
                      need_time=False) -> bool:
    """A yes on a thread already BOOKED, for the booked slot: "yes, will be
    there" to a reminder (Ki 11/18, twice) or "I will be there at 6pm today"
    (Jose 11/20, booked 6pm). Any time or date the renter names must be the
    booked one. A yes that names no time counts only when the message it
    answers carries the booked time (our confirmation or a reminder): a yes
    to anything else Alex wrote, a vague reschedule included, is not ours to
    read. need_time: the renter must name the booked time."""
    doc = doc or {}
    if doc.get("state") != ledger.BOOKED:
        return False
    try:
        booked = datetime.fromisoformat(doc.get("booked_start_iso") or "")
    except (ValueError, TypeError):
        return False
    if booked < now_az - timedelta(hours=1):
        return False             # an old showing: not what they're saying yes to
    answered, _ = _alex_before_reply(msgs, message_id)
    hand = _hand_offer_slot(msgs, message_id, now_az)
    if hand is not None and hand != booked:
        return False             # that yes is to Alex's new time
    named = False
    for c in (cls or {}).get("time_candidates") or []:
        if c.get("date") and c["date"] != booked.date().isoformat():
            return False
        if _hhmm(c.get("time")):
            named = True
            if c["time"].zfill(5) != booked.strftime("%H:%M"):
                return False
    for m in _CLOCK_IN_TEXT.finditer(renter_text or ""):
        named = True
        hm = ((int(m.group(1)) % 12, int(m.group(2))) if m.group(1) is not None
              else (int(m.group(4)) % 12, 0))
        if hm != (booked.hour % 12, booked.minute):
            return False
    if named:
        return True
    return not need_time and booked.strftime("%-I:%M %p") in (answered or "")


def _quiet_confirmation(thread_id) -> str:
    """The renter confirmed their booked tour: nothing to book, nothing to
    send, nobody to Poke. Same labels as a courtesy closer."""
    log.info("booked-tour confirmation %s: no send, no ping", thread_id)
    try:
        if not dry_run():
            gm.modify_labels(thread_id, [HANDLED_LABEL], [AWAITING_LABEL])
    except Exception as e:  # noqa: BLE001
        log.error("confirmation relabel failed: %s", e)
    return "no-send:booked-confirmation"


def _book_hand_offer(thread_id, doc, first_name, address, relay, cls, slot,
                     message_id, now_az) -> str:
    """The renter said yes to a time Alex typed by hand: book exactly that
    time through the normal guards (validate_slot with the renter's declined
    times, the newest-message check and review_gate inside the book paths).
    Never counters or swaps in another time - Alex picked it, so anything that
    won't book goes back to him like before. A reschedule takes the renter
    off their old showing (fold-aware) once the new one is confirmed."""
    when = cal.fmt_showing_time(slot)
    try:
        events = cal.list_events(10)
    except Exception as e:  # noqa: BLE001
        needs_human(thread_id, first_name, address,
                    f"said yes to your {when} but the calendar is unavailable: "
                    f"{str(e)[:60]}", urgent=True)
        return "no-send:calendar-error"
    old_event = (doc or {}).get("event_id") or ""
    try:
        same = [s for s in cal.find_existing_showings(
                    address, events=events, min_lead_hours=0, limit=10)
                if s["start_az"] == slot]
    except Exception as e:  # noqa: BLE001
        log.error("hand-offer showing lookup failed %s: %s", thread_id, e)
        same = []
    new_event = None
    if same:
        new_event = same[0]["event"].get("id", "")
        if new_event and new_event == old_event:
            return _quiet_confirmation(thread_id)
        if slot < now_az + timedelta(hours=2):
            # book_accepted_offer looks events up 2h out; closer than that it
            # could fold them into the wrong showing.
            needs_human(thread_id, first_name, address,
                        f"said yes to your {when} (joins a showing already "
                        "there) - add them by hand", urgent=True)
            return "no-send:hand-offer-too-close"
        result = book_accepted_offer(
            thread_id, dict(doc or {}, offered_event_id=new_event), first_name,
            address, relay, message_id)
    else:
        rf = _renter_facts(doc, cls)
        v = cal.validate_slot(slot, address, events, now_az=now_az,
                              ignore_same_house=True,
                              declined_iso=rf["declined_iso"],
                              earliest_daily=rf["earliest_daily"],
                              latest_daily=rf["latest_daily"],
                              enforce_daily_bounds=False, we_offered=True)
        if not v.get("ok"):
            needs_human(thread_id, first_name, address,
                        f"said yes to your {when} but it won't book "
                        f"({v.get('reason')}) - book it by hand", urgent=True)
            return "no-send:hand-offer-invalid"
        # snap_offered: Alex chose this exact time; never swap in a nearby one.
        result = _book_valid_slot(thread_id, dict(doc or {}, snap_offered=True),
                                  first_name, address, relay, slot, v, events,
                                  message_id, f"reply__{message_id}")
    if result == "sent" and old_event and old_event != new_event:
        try:
            outcome = cal.remove_renter_or_cancel(
                old_event, (doc or {}).get("renter_name") or first_name)
        except Exception as e:  # noqa: BLE001
            log.error("old showing cleanup failed %s: %s", thread_id, e)
            outcome = "kept-unparsed"
        if outcome == "kept-unparsed":
            needs_human(thread_id, first_name, address,
                        f"moved to {when}; take them off their old showing by "
                        "hand")
    return result


def _named_slots(cls, now_az) -> list:
    """Every exact day + time still ahead of us that the renter named in this
    message (the extractor's candidates that carry both a date and a time)."""
    out = []
    for item in _expand_candidates(cls, now_az):
        if item["kind"] == "exact" and item["slots"][0] > now_az \
                and item["slots"][0] not in out:
            out.append(item["slots"][0])
    return out


def _same_slot(named, ours) -> bool:
    """The renter's named time is the one we offered: same weekday, same
    clock time. The date itself is not compared, because the extractor has
    put a correct "Monday at 10" a week out before."""
    return (ours is not None and named.weekday() == ours.weekday()
            and (named.hour, named.minute) == (ours.hour, ours.minute))


def _future_proposals(doc, now_az) -> list:
    """The times we proposed to this renter that have not passed."""
    out = []
    for iso in (doc or {}).get("proposed_slots_iso") or []:
        try:
            dt = datetime.fromisoformat(iso)
        except (ValueError, TypeError):
            continue
        if dt > now_az:
            out.append(dt)
    return out


def _offered_start(doc):
    """When the showing we offered this renter starts, or None when the thread
    has no offered showing on record."""
    doc = doc or {}
    if not doc.get("offered_event_id"):
        return None
    try:
        return datetime.fromisoformat(doc.get("offered_start_iso") or "")
    except (ValueError, TypeError):
        return None


def _book_named_time(thread_id, doc, first_name, address, relay, cls, named,
                     message_id, now_az) -> str:
    """The renter answered an offer with a day and time of their own. A
    showing already on the calendar at this house at exactly that time takes
    them (Tara 2026-12-05: Alex told her by hand about Monday's 10:00 and
    11:00 showings, she wrote "Let's do 11:00 am Monday", and the reply
    drafted confirmed 10:00, the showing the thread had on record). Otherwise
    it books like any time a renter proposes, and the showing they passed
    over is not pushed at them again."""
    doc = dict(doc or {})
    try:
        shows = cal.find_existing_showings(address, limit=10) if address else []
    except Exception as e:  # noqa: BLE001
        log.error("named-time showing lookup failed %s: %s", thread_id, e)
        shows = []
    for slot in named:
        hit = next((s for s in shows if s["start_az"] == slot
                    and s["event"].get("id")), None)
        if hit:
            return book_accepted_offer(
                thread_id, dict(doc, offered_event_id=hit["event"]["id"],
                                offered_start_iso=slot.isoformat()),
                first_name, address, relay, message_id)
    passed_over = list(_renter_facts(doc, cls)["declined_iso"])
    offered = _offered_start(doc)
    if offered is not None:
        passed_over.append(offered.strftime("%Y-%m-%dT%H:%M"))
    cls_own = dict(cls or {})
    cls_own["declined_times"] = [
        {"date": iso[:10], "time": iso[11:16], "after": None, "before": None,
         "raw": "passed over for their own time"} for iso in passed_over]
    return book_proposed_time(thread_id, doc, first_name, address, relay,
                              cls_own, message_id, now_az)


def book_accepted_offer(thread_id, doc, first_name, address, relay, message_id) -> str:
    """Renter said yes to the offered existing slot -> fold in + confirm.
    Books against the EVENT THAT WAS OFFERED when the thread recorded one
    (audit 8/25: a showing created between offer and yes could hijack the fold
    onto the wrong time). The soonest showing is the fallback ONLY for a
    thread that recorded no event. When the recorded one is gone (it passed,
    it starts inside two hours, it came off the calendar) nothing else at the
    house stands in for it: before 2026-12-07 the soonest OTHER showing did,
    and renters got a confirmation for a time nobody had mentioned to them
    (Tom: booked 10:00, drafted 11:00; Ashley: said Tuesday 12:00, drafted
    Thursday 10:30)."""
    if _newer_renter_message_exists(thread_id, message_id):
        needs_human(thread_id, first_name, address,
                    "renter sent another message while their yes was being "
                    "processed - book by hand", urgent=True)
        return "no-send:superseded-by-newer-message"
    existing = None
    looked = False
    want = (doc or {}).get("offered_event_id") or ""
    try:
        # limit=10: the default of 2 hid the offered showing behind two
        # earlier ones at a busy house, and the yes fell through to the first.
        shows = cal.find_existing_showings(address, limit=10)
        if want:
            existing = next(
                (s for s in shows if s["event"].get("id") == want), None)
            if existing is None:
                # Same showing under a new id (deleted and made again).
                offered = _offered_start(doc)
                existing = next(
                    (s for s in shows if s["start_az"] == offered), None)
        else:
            existing = shows[0] if shows else None
        looked = True
    except Exception as e:  # noqa: BLE001
        log.error("accept_offer lookup failed: %s", e)
    if not existing and want and looked:
        needs_human(thread_id, first_name, address,
                    "said yes to a showing I can no longer add them to (it "
                    "passed, starts within two hours, or is off the calendar) "
                    "- book by hand", urgent=True)
        return "no-send:offered-showing-gone"
    if not existing:
        # The renter accepted SOMETHING we can't see - usually a time Alex
        # negotiated by hand with no calendar event yet (Natalie + Yesenia,
        # 8/5: both got "what day works?" right after saying yes). Asking
        # again reads clueless; a human knows what was agreed.
        needs_human(thread_id, first_name, address,
                    "accepted a time but no matching calendar event - book it",
                    urgent=True)
        return "no-send:accept-without-event"

    event_id = existing["event"].get("id", "")
    agent_name = cal.agent_name_from_event(existing["event"])
    stage = f"booked__{event_id}"
    if dry_run():
        ledger.write_shadow(thread_id, stage, {
            "would_calendar": {"fold": True, "event_id": event_id,
                               "renter": first_name},
            "would_body": T.booking_confirmation(
                first_name, address, existing["when_human"], agent_name,
                gate_code=gate_code_for(address)),
        })
        return "shadowed"

    verdict = ledger.reserve_send(thread_id, stage, {"template": "booking_fold"})
    if verdict in ("already-sent", "in-flight"):
        return f"skipped:{verdict}"
    if verdict == "recover":
        msgs = gm.fetch_thread(thread_id)
        if gm.alex_replied_after(msgs, message_id):
            ledger.mark_sent(thread_id, stage, recovered="backfilled")
            return "skipped:recovered"
        if not ledger.takeover_send(thread_id, stage):
            return "skipped:takeover-lost"

    body = T.booking_confirmation(first_name, address,
                                  existing["when_human"], agent_name,
                                  gate_code=gate_code_for(address))
    ok, why = review_gate(thread_id, body, "booking_fold")
    if not ok:
        ledger.mark_failed(thread_id, stage, f"review-blocked: {why}")
        _escalate_review_block(thread_id, why, "booking_fold")
        return "no-send:review-blocked"
    try:
        cal.fold_renter_into_event(existing["event"], first_name)  # event FIRST
        gm.send_reply(thread_id, relay, body)
    except Exception as e:  # noqa: BLE001
        ledger.mark_failed(thread_id, stage, str(e))
        return "skipped:book-failed"
    ledger.mark_sent(thread_id, stage, event_id=event_id)
    try:
        gm.modify_labels(thread_id, [HANDLED_LABEL], [AWAITING_LABEL])
    except Exception as e:  # noqa: BLE001
        ledger.set_labels_pending(thread_id, stage, [HANDLED_LABEL], [AWAITING_LABEL])
        log.error("label failed after fold: %s", e)
    ledger.transition(thread_id, ledger.BOOKED, event_id=event_id,
                      booked_start_iso=existing["start_az"].isoformat(),
                      agent=agent_name)
    try:
        _booked_fyi(f"Booked (added to existing showing): {first_name} - "
                     f"{address.split(',')[0]} - {existing['when_human']}. [FYI]")
    except Exception as e:  # noqa: BLE001
        log.error("fold FYI ping failed: %s", e)
    return "sent"


def _we_offered(doc, start_az) -> bool:
    """True when start_az is a time we already put in front of this renter
    (a proposed slot or the standing offer)."""
    doc = doc or {}
    for iso in list(doc.get("proposed_slots_iso") or []) + [doc.get("offered_start_iso")]:
        try:
            if iso and datetime.fromisoformat(iso) == start_az:
                return True
        except (ValueError, TypeError):
            continue
    return False


# ------------------------------------------------- the renter's own day/time

_HHMM_RE = re.compile(r"^\d{1,2}:\d{2}$")


def _hhmm(value):
    """'14:00' or None (a malformed bound from the extractor is dropped)."""
    return value if isinstance(value, str) and _HHMM_RE.match(value) else None


def _clock(t) -> str:
    return t.strftime("%-I:%M %p")


def _cand_date(cand: dict):
    try:
        return date.fromisoformat((cand or {}).get("date") or "")
    except (TypeError, ValueError):
        return None


def _window_slots(d, after, before) -> list:
    """Every :00/:30 start on day d inside our showing hours AND the renter's
    window, earliest first. Empty when the two don't overlap."""
    lo, hi = rules.SHOWING_WINDOWS[d.weekday()]
    t = datetime.combine(d, lo, tzinfo=AZ_TZ)
    close = datetime.combine(d, hi, tzinfo=AZ_TZ)
    out = []
    while t < close:
        if rules.in_window(t) and rules.respects_renter_bounds(t, after, before):
            out.append(t)
        t += timedelta(minutes=30)
    return out


def _expand_candidates(cls: dict, now_az) -> list:
    """The renter's bookable asks, in the order they gave them: an exact time
    ("Tuesday at 12:30") or a day with a window ("Wednesday between 2 and 5",
    "Friday after 2"). A bare day ("Sunday") is not bookable on its own; it
    gets real times offered on it instead (rules.named_tour_dates)."""
    items = []
    for c in (cls or {}).get("time_candidates") or []:
        d = _cand_date(c)
        if d is None:
            continue
        after, before = _hhmm(c.get("after")), _hhmm(c.get("before"))
        if _hhmm(c.get("time")):
            h, m = map(int, c["time"].split(":"))
            try:
                start = datetime(d.year, d.month, d.day, h, m, tzinfo=AZ_TZ)
            except ValueError:
                continue
            items.append({"kind": "exact", "date": d, "slots": [start],
                          "after": after, "before": before})
        elif (after or before) and d >= now_az.date():
            items.append({"kind": "window", "date": d,
                          "slots": _window_slots(d, after, before),
                          "after": after, "before": before})
    return items


def _asked_when(item: dict) -> str:
    """How the renter's own ask reads back to them."""
    if item["kind"] == "exact":
        return cal.fmt_showing_time(item["slots"][0])
    day = item["date"].strftime("%A, %B %-d")
    fmt = lambda s: _clock(datetime.strptime(s, "%H:%M"))  # noqa: E731
    if item["after"] and item["before"]:
        return f"{day} between {fmt(item['after'])} and {fmt(item['before'])}"
    if item["after"]:
        return f"{day} after {fmt(item['after'])}"
    return f"{day} before {fmt(item['before'])}"


def _hours_line(d) -> str:
    lo, hi = rules.SHOWING_WINDOWS[d.weekday()]
    return f"{d.strftime('%A')}s from {_clock(lo)} to {_clock(hi)}"


def _reason_line(items: list, failures: list) -> str | None:
    """One plain sentence on why the renter's FIRST ask can't be booked, taken
    from what validate_slot and rules.in_window actually said (the review
    blocked counters that turned a renter down "without explaining why")."""
    if not items:
        return None
    first = items[0]
    when = _asked_when(first)
    if first["kind"] == "window" and not first["slots"]:
        return (f"I only show homes on {_hours_line(first['date'])} (Arizona "
                f"time), so {when} falls outside that.")
    why = [r for (it, r) in failures if it is first]
    if not why:
        return None
    if all(r == "past" for r in why):
        return f"{when[0].upper()}{when[1:]} has already passed."
    if first["kind"] == "exact" and "out-of-window" in why:
        # Name the last START time, not the window close: "Fridays from 10:00
        # AM to 6:30 PM, so 6:30 PM falls outside that" contradicted itself
        # and the review blocked it (Marcus, Willetta, 2026-11-11).
        asked = first["slots"][0]
        lo, hi = rules.SHOWING_WINDOWS[asked.weekday()]
        day = asked.strftime("%A")
        if asked.time() < lo:
            return (f"My first tour on {day}s starts at {_clock(lo)} (Arizona "
                    f"time), so {_clock(asked)} is a little early.")
        last = (datetime.combine(asked.date(), hi)
                - timedelta(minutes=rules.SHOWING_MINUTES))
        return (f"My last tour on {day}s starts at {_clock(last)} (Arizona "
                f"time), so {_clock(asked)} is past that.")
    if all(r in ("too-soon", "past") for r in why):
        return ("I need about two hours' notice to get someone out there, so "
                f"{when} is too soon.")
    if all(r in ("renter-cannot-make-it", "violates-renter-bounds")
           for r in why):
        return None
    return f"{when[0].upper()}{when[1:]} is already booked up on my end."


def _weekday_evening(item: dict) -> bool:
    """An exact Mon-Fri ask at or past that day's last tour start."""
    if item["kind"] != "exact":
        return False
    asked = item["slots"][0]
    lo, _ = rules.SHOWING_WINDOWS[asked.weekday()]
    return (asked.weekday() < 5 and asked.time() >= lo
            and not rules.in_window(asked))


def _day_reason(d, now_az) -> str | None:
    """Why a named day got no times: the day is over, or it is full."""
    if d < now_az.date():
        return None
    if d == now_az.date():
        return "Today is already booked up on my end."
    return f"{d.strftime('%A')} is already booked up on my end."


def _with_lead(body: str, lead: str) -> str:
    """Put a first reply's lead-in (standing-rule answer or question ack) right
    after the greeting, so a first message still gets ONE email."""
    return body.replace("\n\n", "\n\n" + lead, 1) if lead else body


_CLOCK_IN_TEXT = re.compile(
    r"\b(\d{1,2})(?::?(\d{2}))\s*(am|pm|a\.m\.|p\.m\.)?|\b(\d{1,2})\s*(am|pm)\b",
    re.IGNORECASE)


def _pick_proposed_slot(doc, cls, renter_text, now_az):
    """Which of our proposed times the renter said yes to. Crystal, 2026-11-08
    (220 N 22nd Pl #2094): offered Tuesday 12:00 and 12:30, she wrote "tuesday
    at 1230 would be great", the classifier called it a plain yes with no
    time, and the old code booked the FIRST proposal, 12:00; the review caught
    the wrong time and she heard nothing. Match the time she named (the
    extractor's candidates, then her own digits); only a bare yes takes the
    first future proposal."""
    future = []
    for iso in (doc or {}).get("proposed_slots_iso") or []:
        try:
            c_dt = datetime.fromisoformat(iso)
        except (ValueError, TypeError):
            continue
        if c_dt > now_az:
            future.append(c_dt)
    if not future:
        return None
    for c in (cls or {}).get("time_candidates") or []:
        if _hhmm(c.get("time")):
            for s in future:
                if s.strftime("%H:%M") == c["time"].zfill(5) and (
                        not c.get("date") or s.date().isoformat() == c["date"]):
                    return s
    named = set()
    for m in _CLOCK_IN_TEXT.finditer(renter_text or ""):
        if m.group(1) is not None:
            named.add((int(m.group(1)) % 12, int(m.group(2))))
        else:
            named.add((int(m.group(4)) % 12, 0))
    hits = [s for s in future if (s.hour % 12, s.minute) in named]
    return hits[0] if hits else future[0]


def _earlier_schedule(msgs: list, current_text: str, now_az):
    """The day/time a renter gave in an EARLIER message, for the review-block
    retry (2026-11-06: "If this rental is still available, we would like to
    tour" got the week's windows although the renter had asked for Sunday a
    message before, and the review blocked it). Each message is read as of
    when it was written, so its "tomorrow" means the right day. Returns
    (cls, text) or (None, current_text)."""
    seen = 0
    for m in reversed(msgs or []):
        if not gm.is_from_relay(m):
            continue
        text = gm.extract_renter_text(m) or ""
        if not text.strip() or text.strip() == (current_text or "").strip():
            continue
        seen += 1
        if seen > 3:
            break
        if not rules.has_schedule_hint(text):
            continue
        said_at = gm.msg_time(m)
        said_at = said_at.astimezone(AZ_TZ) if said_at else now_az
        c = _classify_first_message(text, said_at)
        if c and (_expand_candidates(c, now_az)
                  or [d for d in rules.named_tour_dates(c, text, said_at)
                      if d >= now_az.date()]):
            return c, text
    return None, current_text


def _retry_on_their_day(thread_id, doc, first_name, address, relay, cls,
                        renter_text, message_id, now_az, stage=None, lead="",
                        msgs=None):
    """Book or offer times on the day the renter gave us. A specific time or
    a day+window books (book_proposed_time); a bare day gets real open times
    on it (_offer_times). Used for first messages and, once, after the review
    gate blocks a scheduling ask. None = the renter gave no day to work with."""
    now_az = now_az or datetime.now(AZ_TZ)
    doc = doc or {}
    text = renter_text
    use = cls if cls and (_expand_candidates(cls, now_az) or
                          rules.named_tour_dates(cls, text, now_az)) else None
    if use is None and msgs:
        use, text = _earlier_schedule(msgs, renter_text, now_az)
    if use is None:
        return None
    if _expand_candidates(use, now_az):
        return book_proposed_time(thread_id, doc, first_name, address, relay,
                                  use, message_id, now_az, stage=stage,
                                  lead=lead)
    named = [d for d in rules.named_tour_dates(use, text, now_az)
             if d >= now_az.date()]
    if not named:
        return None
    return _offer_times(thread_id, doc, first_name, address, relay, use, text,
                        message_id, now_az, named,
                        wants_today=bool(use.get("wants_same_day")),
                        stage=stage, lead=lead)


def _offer_times(thread_id, doc, first_name, address, relay, cls, renter_text,
                 message_id, now_az, named_dates, wants_today=False,
                 stage=None, lead="", consolidate=True):
    """Real open times, on the renter's named day(s) first (Victor 2026-10-27),
    with a plain reason when their day has nothing open. Times WE pick stay
    Alex-only (counter_slots). consolidate=True first offers a showing already
    on the calendar at this house on their day, once per thread. Returns the
    send result, or None when there is nothing at all to offer."""
    stage = stage or f"reply__{message_id}"
    doc = doc or {}
    try:
        # A week, not three days: a Thursday ask for next Tuesday was being
        # checked against a calendar that stopped at Sunday.
        events = cal.list_events(8)
    except Exception as e:  # noqa: BLE001
        log.error("offer slot fetch failed: %s", e)
        events = []
    vf = _renter_facts(doc, cls)
    if (consolidate and named_dates and address
            and doc.get("last_reply_template") not in OFFER_TEMPLATES):
        try:
            hits = [h for h in cal.find_existing_showings(
                        address, events=events, limit=10)
                    if h["start_az"].date() in named_dates
                    and cal.slot_acceptable_to_renter(
                        h["start_az"], vf["declined_iso"],
                        vf["earliest_daily"], vf["latest_daily"])]
        except Exception as e:  # noqa: BLE001
            log.error("existing-showing lookup before offer failed: %s", e)
            hits = []
        if hits:
            near = hits[0]
            first = stage.startswith("first_reply")
            body = (T.offer_existing(first_name, address, near["when_human"])
                    if first else
                    T.offer_existing_reply(first_name, near["when_human"]))
            template = "offer_existing" if first else "offer_existing_reply"
            result = send_stage(thread_id, stage, relay, _with_lead(body, lead),
                                [AWAITING_LABEL], [], {"template": template},
                                message_id)
            if result == "sent":
                ledger.transition(
                    thread_id, ledger.OFFERED,
                    offered_start_iso=near["start_az"].isoformat(),
                    offered_event_id=near["event"].get("id", ""))
            return result
    cand = []
    try:
        kw = dict(now_az=now_az, declined_iso=vf["declined_iso"],
                  earliest_daily=vf["earliest_daily"],
                  latest_daily=vf["latest_daily"])
        if address and named_dates:
            per_day = 1 if len(named_dates) > 1 else 2
            for d in named_dates:
                cand += cal.counter_slots(address, events, count=per_day,
                                          only_dates={d}, **kw)
        if address and not cand:
            cand = cal.counter_slots(address, events, **kw)
    except Exception as e:  # noqa: BLE001
        log.error("offer counter_slots failed: %s", e)
    if not cand:
        return None
    # No Poke when today is full: the reply offers the next openings and the
    # renter picks one (Alex 2026-11-08: "kill the today poke").
    today_missed = wants_today and cand[0].date() != now_az.date()
    reason = None
    if named_dates and not today_missed and not any(
            c.date() in named_dates for c in cand):
        reason = _day_reason(named_dates[0], now_az)
    result = send_stage(
        thread_id, stage, relay,
        _with_lead(T.propose_times(first_name,
                                   [cal.fmt_showing_time(s) for s in cand],
                                   today_closed=today_missed, reason=reason),
                   lead),
        [AWAITING_LABEL], [], {"template": "propose_times"}, message_id)
    if result == "sent":
        # A proposal must be bookable when accepted (Makynna 2026-08-24: her
        # yes to a proposed slot dead-ended in NEEDS_HUMAN because no event
        # existed behind it).
        ledger.upsert_thread(thread_id,
                             proposed_slots_iso=[c.isoformat() for c in cand])
    return result


def book_proposed_time(thread_id, doc, first_name, address, relay, cls,
                       message_id, now_az, stage=None, lead="") -> str:
    """Book the renter's own time or window, else counter on their day with a
    reason. stage/lead let a first message use this same path ("first_reply",
    with its standing-rule answer or question ack inline)."""
    stage = stage or f"reply__{message_id}"
    # Calendar read failing here used to kill the whole handler AFTER the
    # "classified" outcome was recorded - Andrea's propose_time vanished
    # without a trace in the 7/30-8/1 shadow. Fail loud and safe instead.
    try:
        events = cal.list_events(10)
    except Exception as e:  # noqa: BLE001
        log.error("book_proposed_time list_events failed: %s", e)
        needs_human(thread_id, first_name, address,
                    f"calendar unavailable while booking: {str(e)[:80]}")
        return "no-send:calendar-error"
    # CONSOLIDATE ONCE (Alec 2026-08-25: three identical "come at 3:15"
    # replies to a renter who asked for 6pm every time). The existing
    # slot gets offered a single time; once the renter answers an offer
    # with their own valid time, that time books - a second trip beats
    # a lost lead.
    already_offered = (doc or {}).get("last_reply_template") in OFFER_TEMPLATES
    rf = _renter_facts(doc, cls)
    items = _expand_candidates(cls, now_az)
    failures = []
    for item in items:
        # An exact time is the renter's own: Alex, then Jace, then Rhett. A
        # window tries every slot with Alex first and only then lets Jace or
        # Rhett cover, so an open Alex slot at 3 beats a Jace slot at 2.
        passes = (True,) if item["kind"] == "exact" else (False, True)
        for allow_cover in passes:
            last_pass = allow_cover == passes[-1]
            for start_az in item["slots"]:
                if start_az < now_az:
                    if last_pass:
                        failures.append((item, "past"))
                    continue
                kw = dict(bounds={"after": item["after"],
                                  "before": item["before"]},
                          now_az=now_az,
                          declined_iso=rf["declined_iso"],
                          earliest_daily=rf["earliest_daily"],
                          latest_daily=rf["latest_daily"],
                          enforce_daily_bounds=False,
                          we_offered=_we_offered(doc, start_az),
                          allow_cover=allow_cover)
                v = cal.validate_slot(start_az, address, events,
                                      ignore_same_house=already_offered, **kw)
                if (v.get("fold") and item["kind"] == "window"
                        and not rules.respects_renter_bounds(
                            v["fold"]["start_az"], item["after"],
                            item["before"])):
                    # A showing already on the calendar outside the renter's
                    # window is no use to them: book inside the window.
                    v = cal.validate_slot(start_az, address, events,
                                          ignore_same_house=True, **kw)
                if v.get("fold"):
                    existing = v["fold"]
                    result = send_stage(
                        thread_id, stage, relay,
                        _with_lead(T.offer_existing(first_name, address,
                                                    existing["when_human"]),
                                   lead),
                        [AWAITING_LABEL], [], {"template": "offer_existing_p2"},
                        message_id)
                    if result == "sent":
                        # Arm the offer properly so a yes folds into THIS
                        # event (before 8/25 the p2 offer never recorded
                        # what it offered).
                        ledger.transition(
                            thread_id, ledger.OFFERED,
                            offered_start_iso=existing["start_az"].isoformat(),
                            offered_event_id=existing["event"].get("id", ""))
                    return result
                if not v.get("ok"):
                    if last_pass:
                        failures.append((item, v.get("reason")))
                    continue
                return _book_valid_slot(thread_id, doc, first_name, address,
                                        relay, start_az, v, events,
                                        message_id, stage, lead,
                                        renter_facts=rf)

    # Nothing they asked for can be booked. The days they named, in order.
    days = []
    for d in [i["date"] for i in items] + [
            _cand_date(c) for c in (cls or {}).get("time_candidates") or []]:
        if d is not None and d >= now_az.date() and d not in days:
            days.append(d)
    reason = _reason_line(items, failures)

    # CONSOLIDATE BEFORE COUNTERING (Alex 2026-11-04, Kylinn/Marigold: asked
    # for 4:00 today at 2:17pm, too little notice, while a 5:30 showing sat on
    # the calendar at the same house; "tell that girl we're doing a showing
    # today at 5:30, there's no need for me to jump in"). When the renter's own
    # time can't work but the house already has a showing on the day they
    # asked for, offer that showing before any list of open times. Once only:
    # an earlier offer means they already heard about it.
    if items and days and not already_offered:
        try:
            hits = [hh for hh in cal.find_existing_showings(
                        address, events=events, min_lead_hours=1, limit=10)
                    if hh["start_az"].date() in days
                    and cal.slot_acceptable_to_renter(hh["start_az"],
                                                      rf["declined_iso"],
                                                      rf["earliest_daily"],
                                                      rf["latest_daily"])]
        except Exception as e:  # noqa: BLE001
            log.error("existing-showing lookup before counter failed: %s", e)
            hits = []
        if hits:
            near = hits[0]
            result = send_stage(
                thread_id, stage, relay,
                _with_lead(T.counter_existing(first_name, address,
                                              _asked_when(items[0]),
                                              near["when_human"],
                                              reason=reason), lead),
                [AWAITING_LABEL], [], {"template": "counter_existing"}, message_id)
            if result == "sent":
                ledger.transition(thread_id, ledger.OFFERED,
                                  offered_start_iso=near["start_az"].isoformat(),
                                  offered_event_id=(near["event"] or {}).get("id"))
            return result

    # Counter with real open times ON THE DAY THEY ASKED first (2026-11-05/06:
    # Sunday and "Saturday 3:30" asks got Monday/Tuesday times "without
    # explaining why", and the review blocked them), then the nearest anywhere.
    # Times we pick stay Alex-only.
    slots = []
    try:
        kw = dict(now_az=now_az, declined_iso=rf["declined_iso"],
                  earliest_daily=rf["earliest_daily"],
                  latest_daily=rf["latest_daily"])
        late = items[0]["date"] if items and _weekday_evening(items[0]) else None
        if late:
            # A weekday time past closing gets that week's Saturday (Sunday if
            # Saturday is full); a weekday morning is no use to someone asking
            # for the evening (Marcus 2026-11-11, "Friday at 630pm" at
            # Willetta; Alex: "why aren't we pushing for Saturday", "Should be
            # automatic. Offer Saturday"). Weekend asks keep their own day
            # (Crystal 11/6).
            sat = late + timedelta(days=5 - late.weekday())
            for d in (sat, sat + timedelta(days=1)):
                slots = cal.counter_slots(address, events, only_dates={d}, **kw)
                if slots:
                    break
        else:
            per_day = 2 if len(days) == 1 else 1
            for d in days:
                slots += cal.counter_slots(address, events, count=per_day,
                                           only_dates={d}, **kw)
                if len(slots) >= 2:
                    break
            slots = slots[:2]
        if not slots:
            slots = cal.counter_slots(address, events, **kw)
    except Exception as e:  # noqa: BLE001
        log.error("counter_slots failed: %s", e)
        slots = []
    if not slots:
        needs_human(thread_id, first_name, address, "no valid slots to counter")
        return "no-send:needs-human"
    if reason is None and days and not any(s.date() in days for s in slots):
        reason = _day_reason(days[0], now_az)
    result = send_stage(thread_id, stage, relay,
                        _with_lead(T.counter_proposal(
                            first_name, [cal.fmt_showing_time(s) for s in slots],
                            reason=reason), lead),
                        [AWAITING_LABEL], [], {"template": "counter"}, message_id)
    if result == "sent":
        ledger.upsert_thread(thread_id,
                             proposed_slots_iso=[c.isoformat() for c in slots])
    return result


def _book_valid_slot(thread_id, doc, first_name, address, relay, start_az, v,
                     events, message_id, stage, lead="",
                     renter_facts=None) -> str:
    """A validated slot: snap to a showing minutes away, or create the event
    and confirm (event FIRST, then the email, then labels, then the FYI).
    renter_facts (_renter_facts) keeps the snap off a showing the renter
    already turned down or cannot make."""
    rf = renter_facts or {}
    if _newer_renter_message_exists(thread_id, message_id):
        needs_human(thread_id, first_name, address,
                    "renter sent another message while this one was "
                    "being processed - book by hand", urgent=True)
        return "no-send:superseded-by-newer-message"

    # ADJACENCY SNAP (Alex 2026-08-30: "we always try and consolidate").
    # T booked 5pm and Schneider 6pm at the same house minutes apart
    # because consolidate-ONCE was already spent on both threads. When the
    # renter's own valid proposal lands within an hour of an existing
    # same-house showing, the existing slot gets offered ONE more time,
    # framed as convenience and triggered only by their proposal - once
    # per thread, so the Alec repeat-push pattern cannot come back.
    # Within five minutes of the existing slot there is nothing left to
    # negotiate: fold them straight in and confirm the existing time.
    if not (doc or {}).get("snap_offered") and not dry_run():
        near = None
        for hit in cal.find_existing_showings(address, events=events,
                                              limit=4):
            gap_s = abs((hit["start_az"] - start_az).total_seconds())
            if gap_s > 3600:
                continue
            # Never push a showing the renter already turned down or said
            # they cannot make; their own time books instead (Ashley
            # 2026-12-05: offered Monday 10:00, answered "12 or later, maybe
            # 11:30 or even 11", and the reply drafted pushed 10:00 again).
            # A showing at their own time (within five minutes) is theirs.
            if gap_s > 300 and not cal.slot_acceptable_to_renter(
                    hit["start_az"], rf.get("declined_iso"),
                    rf.get("earliest_daily"), rf.get("latest_daily")):
                continue
            near = hit
            break
        if near:
            ev_id = near["event"].get("id", "")
            diff_s = abs((near["start_az"] - start_az).total_seconds())
            stage_probe = stage
            if diff_s <= 300:
                verdict = ledger.reserve_send(
                    thread_id, stage_probe, {"template": "booking_fold_snap"})
                if verdict in ("already-sent", "in-flight"):
                    return f"skipped:{verdict}"
                if verdict == "recover":
                    msgs2 = gm.fetch_thread(thread_id)
                    if gm.alex_replied_after(msgs2, message_id):
                        ledger.mark_sent(thread_id, stage_probe,
                                         recovered="backfilled")
                        return "skipped:recovered"
                    if not ledger.takeover_send(thread_id, stage_probe):
                        return "skipped:takeover-lost"
                agent_name = cal.agent_name_from_event(near["event"])
                body = _with_lead(T.booking_confirmation(
                    first_name, address, near["when_human"], agent_name,
                    gate_code=gate_code_for(address)), lead)
                ok, why = review_gate(thread_id, body, "booking_fold_snap")
                if not ok:
                    ledger.mark_failed(thread_id, stage_probe,
                                       f"review-blocked: {why}")
                    _escalate_review_block(thread_id, why, "booking_fold_snap")
                    return "no-send:review-blocked"
                try:
                    cal.fold_renter_into_event(near["event"], first_name)
                except Exception as e:  # noqa: BLE001
                    ledger.mark_failed(thread_id, stage_probe, f"fold: {e}")
                    return "skipped:event-failed"
                try:
                    gm.send_reply(thread_id, relay, body)
                except Exception as e:  # noqa: BLE001
                    ledger.mark_failed(thread_id, stage_probe,
                                       f"send-after-fold: {e} event_id={ev_id}")
                    return "skipped:send-failed-event-created"
                ledger.mark_sent(thread_id, stage_probe, event_id=ev_id)
                ledger.transition(thread_id, ledger.BOOKED, event_id=ev_id,
                                  snap_offered=True)
                try:
                    gm.modify_labels(thread_id, [HANDLED_LABEL],
                                     [AWAITING_LABEL])
                except Exception as e:  # noqa: BLE001
                    ledger.set_labels_pending(thread_id, stage_probe,
                                              [HANDLED_LABEL],
                                              [AWAITING_LABEL])
                    log.error("label failed after snap fold: %s", e)
                try:
                    _booked_fyi(
                        f"Booked (joined existing): {first_name} - "
                        f"{address.split(',')[0]} - {near['when_human']}. [FYI]")
                except Exception as e:  # noqa: BLE001
                    log.error("snap fold FYI ping failed: %s", e)
                return "sent"
            their_when = cal.fmt_showing_time(start_az)
            result = send_stage(
                thread_id, stage_probe, relay,
                _with_lead(T.snap_offer(first_name, address,
                                        near["when_human"], their_when), lead),
                [AWAITING_LABEL], [], {"template": "offer_existing_snap"},
                message_id)
            if result == "sent":
                ledger.transition(
                    thread_id, ledger.OFFERED,
                    offered_start_iso=near["start_az"].isoformat(),
                    offered_event_id=ev_id,
                    snap_offered=True)
            return result

    agent, same_day = v["agent"], v["same_day"]
    jace_cover = v.get("jace_cover")
    when_human = cal.fmt_showing_time(start_az)
    jace_ping = None
    if jace_cover:
        # Booked on Alex though he has something then: he delegates it
        # (2026-11-27, "assign them all to me and then I'll delegate").
        jace_ping = (f"Booked, you're double-booked: {first_name} at {address.split(',')[0]} "
                     f"{start_az.strftime('%a %-m/%-d %-I:%M %p')}. Hand it to Jace or Rhett.")

    if dry_run():
        ledger.write_shadow(thread_id, f"booked__pending_{message_id}", {
            "would_calendar": {"create": True, "start": start_az.isoformat(),
                               "agent": agent["name"], "same_day": same_day,
                               "jace_cover": jace_cover},
            "would_body": _with_lead(T.booking_confirmation(
                first_name, address, when_human, agent["name"],
                gate_code=gate_code_for(address)), lead),
            "would_poke": jace_ping,
        })
        return "shadowed"

    stage_probe = stage
    verdict = ledger.reserve_send(thread_id, stage_probe,
                                  {"template": "booking_new"})
    if verdict in ("already-sent", "in-flight"):
        return f"skipped:{verdict}"
    if verdict == "recover":
        msgs = gm.fetch_thread(thread_id)
        if gm.alex_replied_after(msgs, message_id):
            ledger.mark_sent(thread_id, stage_probe, recovered="backfilled")
            return "skipped:recovered"
        if not ledger.takeover_send(thread_id, stage_probe):
            return "skipped:takeover-lost"

    body = _with_lead(T.booking_confirmation(first_name, address, when_human,
                                             agent["name"],
                                             gate_code=gate_code_for(address)), lead)
    ok, why = review_gate(thread_id, body, "booking_new")
    if not ok:
        ledger.mark_failed(thread_id, stage_probe, f"review-blocked: {why}")
        _escalate_review_block(thread_id, why, "booking_new")
        return "no-send:review-blocked"
    try:
        event_id = cal.create_showing_event(address, first_name, start_az, agent)
    except Exception as e:  # noqa: BLE001
        ledger.mark_failed(thread_id, stage_probe, f"create_event: {e}")
        return "skipped:event-failed"
    try:
        gm.send_reply(thread_id, relay, body)
    except Exception as e:  # noqa: BLE001
        ledger.mark_failed(thread_id, stage_probe, f"send-after-event: {e} "
                           f"event_id={event_id}")
        return "skipped:send-failed-event-created"
    ledger.mark_sent(thread_id, stage_probe, event_id=event_id)
    try:
        gm.modify_labels(thread_id, [HANDLED_LABEL], [AWAITING_LABEL])
    except Exception as e:  # noqa: BLE001
        ledger.set_labels_pending(thread_id, stage_probe,
                                  [HANDLED_LABEL], [AWAITING_LABEL])
        log.error("label failed after booking: %s", e)
    ledger.transition(thread_id, ledger.BOOKED, event_id=event_id,
                      booked_start_iso=start_az.isoformat(), agent=agent["name"])
    # Booked FYI on EVERY booking (Alex 2026-08-23: v2 only pinged cover
    # assignments; regular bookings reached the calendar but never his
    # phone). Cover bookings keep the urgent reply-fast copy.
    try:
        _booked_fyi(jace_ping or (
            f"Booked: {first_name} - {address.split(',')[0]} - "
            f"{start_az.strftime('%a %-m/%-d %-I:%M %p')} with "
            f"{agent['name'].split()[0]}. [FYI]"))
    except Exception as e:  # noqa: BLE001
        log.error("booked FYI ping failed: %s", e)
    return "sent"


def _booked_fyi(msg: str) -> bool:
    """Booked-showing FYI to Alex. Poke is retired (2026-11-25), so it goes
    out as an alert email; the Mac's zillow_alert_relay texts every
    zillow/alerts-log email to his phone within 2 minutes (2026-11-27)."""
    return bool(gm.alert_email(msg, msg + "\n\nIt is on your calendar. "
                               "Delegate from the invite if you can't make it."))


def handle_cancellation(thread_id, doc, first_name, relay, message_id,
                        cls=None, address=None) -> str:
    event_id = doc.get("event_id")
    # Reason-aware (Jamie 2026-08-22, "dead battery"): when the renter SAID
    # why, never ask why again. Slot-aware: after clearing them off the
    # calendar, offer the next remaining showing at the home if one exists.
    reason_given = bool((cls or {}).get("cancel_reason"))
    if dry_run():
        ledger.write_shadow(thread_id, f"reply__{message_id}", {
            "would_calendar": {"cancel": True, "event_id": event_id},
            "would_body": T.reschedule_after_cancel(first_name, reason_given),
        })
        return "shadowed"
    if _newer_renter_message_exists(thread_id, message_id):
        # bug-echo 2026-08-27: an "actually never mind" sitting unread must
        # not lose the race to the cancel - clearing a showing is as
        # irreversible as booking one.
        needs_human(thread_id, first_name,
                    address or doc.get("property_address") or "",
                    "cancellation arrived but the renter sent another message "
                    "right after - read both before touching the calendar",
                    urgent=True)
        return "no-send:superseded-by-newer-message"
    if event_id:
        try:
            # Fold-aware: shared consolidated events survive one renter's
            # cancel; only a solo event is deleted (Alex 2026-08-22). An
            # unparseable event is KEPT and a human untangles the calendar.
            outcome = cal.remove_renter_or_cancel(
                event_id, doc.get("renter_name") or "")
            if outcome == "kept-unparsed":
                needs_human(thread_id, first_name,
                            address or doc.get("property_address") or "",
                            "cancel received but their calendar event couldn't "
                            "be safely edited - clean it up by hand",
                            urgent=True)
        except Exception as e:  # noqa: BLE001
            log.error("cancel/remove failed (continuing): %s", e)
    next_when = None
    next_slot = None
    addr = address or doc.get("property_address") or ""
    if addr:
        try:
            for slot in cal.find_existing_showings(addr):
                if slot["event"].get("id") != event_id:
                    next_when = slot["when_human"]
                    next_slot = slot
                    break
        except Exception as e:  # noqa: BLE001
            log.error("post-cancel slot lookup failed: %s", e)
    result = send_stage(thread_id, f"reply__{message_id}", relay,
                        T.reschedule_after_cancel(first_name, reason_given,
                                                  next_when),
                        [AWAITING_LABEL], [HANDLED_LABEL],
                        {"template": "reschedule"}, message_id)
    # Arm (or clear) the offer state to match what the reply actually said
    # (bug-echo 2026-08-27: the old transition left the CANCELED showing's
    # offered_event_id in place - transition merges - so a later "yes"
    # folded the renter back into the showing they had just canceled).
    if next_slot is not None:
        ledger.transition(thread_id, ledger.OFFERED, event_id=None,
                          booked_start_iso=None,
                          offered_start_iso=next_slot["start_az"].isoformat(),
                          offered_event_id=next_slot["event"].get("id", ""))
    else:
        ledger.transition(thread_id, ledger.AWAITING_TIME, event_id=None,
                          booked_start_iso=None, offered_start_iso=None,
                          offered_event_id=None)
    return result


def handle_alex_owned_reply(thread_id, doc, msgs, renter_text, message_id) -> str:
    """Alex runs this conversation - the service never sends here. But a
    cancellation of a booked showing is time-critical (someone will drive
    out), so the calendar clears immediately and Alex gets a needs-you ping;
    his Poke reply becomes the why/reschedule message via /send-approved.
    Protocol set by Alex 2026-08-05 after Natalie/Apricot canceled into
    silence: cancel calendar first, ask why, nudge to reschedule."""
    event_id = doc.get("event_id")
    if not event_id and doc.get("state") != ledger.BOOKED:
        return "skipped:alex-owned"
    last_alex = next((gm.msg_body(m) for m in reversed(msgs) if gm.is_from_alex(m)), "")
    cls = rules.snap_weekday_dates(
        llm.classify_reply(renter_text, last_alex, datetime.now(AZ_TZ),
                           transcript=gm.thread_transcript(msgs)),
        datetime.now(AZ_TZ))
    if cls["intent"] != "cancellation":
        return "skipped:alex-owned"
    ledger.record_message_outcome(message_id, "classified", cls)
    if dry_run():
        ledger.write_shadow(thread_id, f"reply__{message_id}", {
            "would_calendar": {"cancel": True, "event_id": event_id},
            "would_poke": "alex-owned cancellation",
        })
        return "shadowed"
    if event_id:
        try:
            # Fold-aware: shared consolidated events survive one renter's
            # cancel; only a solo event is deleted (Alex 2026-08-22). Kept-
            # unparsed needs no extra ping here - this path already escalates.
            cal.remove_renter_or_cancel(event_id, doc.get("renter_name") or "")
        except Exception as e:  # noqa: BLE001
            log.error("cancel/remove failed (continuing): %s", e)
    try:
        gm.modify_labels(thread_id, [NEEDS_REPLY_LABEL], [HANDLED_LABEL])
    except Exception as e:  # noqa: BLE001
        log.error("cancel relabel failed: %s", e)
    ledger.transition(thread_id, ledger.AWAITING_TIME, event_id=None,
                      booked_start_iso=None)
    needs_human(thread_id, doc.get("renter_name") or "the renter",
                doc.get("property_address") or "the property",
                "canceled the booked showing - calendar cleared. Reply with "
                "your message to them (ask why, offer a new time)")
    return "no-send:alex-owned-cancel"


# ---------------------------------------------------------------- routing

def route_message(thread_id: str, subject: str, sender: str, message_id: str) -> str:
    sender_l = (sender or "").lower()
    if gm.ALEX_EMAIL in sender_l:
        return "skipped:self-send"

    if not ledger.claim_message(message_id or f"noid-{thread_id}", thread_id):
        return "skipped:dup-delivery"

    msgs = gm.fetch_thread(thread_id)
    if not msgs:
        ledger.record_message_outcome(message_id, "empty-thread")
        return "skipped:empty-thread"

    renter_msg = gm.message_by_id(msgs, message_id) or gm.last_renter_message(msgs)
    renter_text = gm.extract_renter_text(renter_msg) if renter_msg else ""

    if renter_text and not ledger.claim_content_hash(thread_id, renter_text):
        ledger.record_message_outcome(message_id, "dup-content")
        return "skipped:dup-content"

    if gm.alex_replied_after(msgs, message_id):
        ledger.record_message_outcome(message_id, "already-answered")
        return "skipped:already-answered"

    doc = ledger.get_thread(thread_id)
    first_name, address = parse_subject(subject)
    if (not first_name or not address) and msgs:
        # Subject shapes like "requesting to tour" used to lose both fields
        # ("Hi there" greetings, blank-address confirmations, and a leased
        # home could get a showing invite because the blocked check had no
        # address). The body always carries them (2026-08-22).
        b_name, b_addr = gm.extract_identity_from_body(msgs[0])
        first_name = first_name or b_name
        address = address or b_addr

    if doc is None and first_name and len(msgs) <= 2 and not any(
            gm.is_from_alex(m) for m in msgs):
        relay = gm.relay_from_sender(sender) or gm.relay_from_thread(msgs)
        if not relay:
            ledger.record_message_outcome(message_id, "no-relay")
            return "error-no-relay"
        try:
            out = handle_new_inquiry(thread_id, first_name, address, relay,
                                     renter_text, message_id)
        except Exception as e:  # noqa: BLE001
            log.exception("handle_new_inquiry crashed on %s", thread_id)
            ledger.record_message_outcome(
                message_id, f"error:{type(e).__name__}",
                extra={"error": str(e)[:300], "renter_text": renter_text[:200]})
            return f"error:{type(e).__name__}"
        ledger.record_message_outcome(message_id, out,
                                      extra={"renter_text": renter_text[:200]})
        return out

    if doc is None:
        if not any(gm.is_from_relay(m) for m in msgs):
            ledger.record_message_outcome(message_id, "not-zillow")
            return "skipped:not-zillow"
        # Legacy in-flight thread from the pre-ledger era: reconstruct.
        name = first_name or "there"
        addr = address or ""
        alex_bodies = [gm.msg_body(m).lower() for m in msgs if gm.is_from_alex(m)]
        if any("you're all set" in b for b in alex_bodies):
            state = ledger.BOOKED
        # TRIPWIRE: the phrases grepped below are COUPLED to templates.py
        # (booking_confirmation "You're all set", leased_reply "has been
        # rented... no longer available"). Editing those template strings
        # silently breaks this legacy-thread reconstruction - update both.
        elif any("has been rented" in b or "no longer available" in b
                 for b in alex_bodies):
            # The sweep already told this renter the home is rented - never
            # reconstruct as waiting (alondra's thread got nudged into a tour
            # invite for a leased house, 8/4).
            state = ledger.LEASED
        else:
            state = ledger.AWAITING_TIME
        ledger.create_thread(thread_id, state=state, renter_name=name,
                             property_address=addr,
                             relay_email=gm.relay_from_thread(msgs),
                             reconstructed=True)
        doc = ledger.get_thread(thread_id)

    try:
        out = handle_reply(thread_id, doc, msgs, renter_text,
                           message_id or gm.msg_id(renter_msg or {}) or thread_id)
    except Exception as e:  # noqa: BLE001
        log.exception("handle_reply crashed on %s", thread_id)
        ledger.record_message_outcome(
            message_id, f"error:{type(e).__name__}",
            extra={"error": str(e)[:300], "renter_text": renter_text[:200]})
        return f"error:{type(e).__name__}"
    ledger.record_message_outcome(message_id, out,
                                  extra={"renter_text": renter_text[:200]})
    return out


# ---------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, text):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        self._send(200, f"zillow-pipeline ok (dry_run={dry_run()})")

    def do_POST(self):
        if self.path.startswith(website_lead.PATH_PREFIX):
            # Netlify form webhook: token lives in the URL, see website_lead.py
            self._website_lead()
            return
        secret = self.headers.get("X-Webhook-Secret", "")
        required = (REPROCESS_SECRET
                    if self.path.rstrip("/") in ("/reprocess", "/send-approved")
                    else WEBHOOK_SECRET)
        if required and secret != required:
            self._send(401, "bad secret")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw or b"{}")
        except Exception as e:  # noqa: BLE001
            self._send(400, f"bad json: {e}")
            return

        try:
            if self.path.rstrip("/") == "/send-approved":
                # Poke approval loop: Alex answered a needs-you ping; the
                # approval MCP relays it here. The SERVICE stays the single
                # writer - Poke never emails renters, it commands this endpoint.
                thread_id = payload.get("thread_id", "")
                answer = (payload.get("answer") or "").strip()
                if not thread_id or not answer:
                    self._send(400, "missing thread_id or answer")
                    return
                doc = ledger.get_thread(thread_id)
                if not doc:
                    self._send(404, "unknown thread")
                    return
                relay = doc.get("relay_email") or ""
                if not relay:
                    msgs = gm.fetch_thread(thread_id)
                    relay = gm.relay_from_thread(msgs)
                if not relay:
                    self._send(422, "no relay address on thread")
                    return
                first_name = doc.get("renter_name") or "there"
                # Alex may have already answered by hand (Jamie 8/22: manual
                # reply at 1:16 PM, approved send 3 min later = double
                # apology). But the pipeline's own acks also come from Alex's
                # address, and blocking on those ate approved answers (audit
                # 8/25: inquiry ack -> ping -> approved answer returned
                # skipped:alex-replied-last). Only a MANUAL reply blocks:
                # an Alex message NEWER than our needs-you ping.
                if not payload.get("force"):
                    try:
                        msgs_chk = gm.fetch_thread(thread_id)
                        if msgs_chk and gm.is_from_alex(msgs_chk[-1]):
                            # The voucher holding line is ours too, and Alex's
                            # real answer is exactly what follows it.
                            own_at = _last_own_word_at(doc)
                            m_at = gm.msg_time(msgs_chk[-1])
                            manual = True
                            if own_at is not None and m_at is not None:
                                manual = m_at > own_at
                            if manual:
                                self._send(200, "skipped:alex-replied-last")
                                return
                        # bug-echo 2026-08-27: Alex may be answering a ping
                        # from HOURS ago; if the renter wrote again since the
                        # ping, his approved answer may no longer fit - hold
                        # it and re-ping instead of sending blind.
                        ping_at = doc.get("last_needs_human_ping_at")
                        if msgs_chk and ping_at is not None:
                            newest_renter_at = None
                            for m in msgs_chk:
                                if gm.is_from_relay(m):
                                    t = gm.msg_time(m)
                                    if t is not None:
                                        newest_renter_at = t
                            if (newest_renter_at is not None
                                    and newest_renter_at > ping_at):
                                needs_human(
                                    thread_id, first_name,
                                    doc.get("property_address") or "",
                                    "renter wrote AGAIN after the ping you "
                                    "answered - re-read the thread, then "
                                    "resend your answer (or a new one)",
                                    urgent=True)
                                self._send(200, "skipped:renter-wrote-again")
                                return
                    except Exception as e:  # noqa: BLE001
                        log.error("send-approved freshness check failed "
                                  "(continuing): %s", e)
                stage = f"approved__{ledger.content_hash(answer)}"
                # Label choice follows the thread's state (2026-08-29, Alex:
                # "labels aren't mapping right"): an approved answer on a
                # BOOKED/LEASED/CLOSED thread is a wrap-up, so it lands on
                # handled - re-applying awaiting-renter left every booked
                # thread looking open in Gmail. Open states keep the old
                # behavior: awaiting the renter's next reply.
                if doc.get("state") in (ledger.BOOKED, ledger.LEASED,
                                        ledger.CLOSED):
                    add_l, rm_l = [HANDLED_LABEL], [AWAITING_LABEL,
                                                    NEEDS_REPLY_LABEL]
                else:
                    add_l, rm_l = [AWAITING_LABEL], [NEEDS_REPLY_LABEL]
                result = send_stage(
                    thread_id, stage, relay,
                    T.approved_answer(first_name, answer),
                    add_l, rm_l,
                    {"template": "approved_answer", "approved_via": "poke"})
                if result == "sent" and doc.get("state") in (
                        ledger.NEEDS_HUMAN, ledger.CLOSED):
                    # CLOSED included 2026-08-22: Jamie's price-drop reply
                    # landed on a dead-closed thread that stayed CLOSED and
                    # could not book until hand-reopened.
                    ledger.transition(thread_id, ledger.AWAITING_TIME)
                self._send(200, result)
                return

            if self.path.rstrip("/") == "/reprocess":
                thread_id = payload.get("thread_id", "")
                message_id = payload.get("message_id", "") or f"reproc-{thread_id}-{datetime.now(AZ_TZ).strftime('%Y%m%d%H%M')}"
                if not thread_id:
                    self._send(400, "missing thread_id")
                    return
                result = route_message(thread_id, payload.get("subject", ""),
                                       payload.get("sender", ""), message_id)
                self._send(200, result)
                return

            thread_id, subject, sender, message_id = gm.extract_event(payload)
            if not thread_id:
                self._send(200, "ignored-no-thread")
                return
            result = route_message(thread_id, subject or "", sender or "",
                                   message_id or "")
            self._send(200, result)
        except Exception as e:  # noqa: BLE001
            log.exception("handler error")
            self._send(200, f"error-logged: {e}")

    def _website_lead(self):
        if not website_lead.path_matches(self.path):
            self._send(404, "not found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw or b"{}")
        except Exception as e:  # noqa: BLE001
            self._send(400, f"bad json: {e}")
            return
        try:
            code, text = website_lead.handle(payload, gm.poke_ping)
        except Exception as e:  # noqa: BLE001
            log.exception("website lead handler error")
            code, text = 200, f"error-logged: {e}"
        self._send(code, text)

    def log_message(self, *args):
        pass


def main():
    missing = [k for k in ("COMPOSIO_API_KEY", "COMPOSIO_CONNECTED_ACCOUNT_ID")
               if not os.environ.get(k)]
    if missing:
        log.warning("Missing env vars: %s", ", ".join(missing))
    # Ledger init failure must not crash-loop the service. Without a ledger the
    # pipeline FAILS CLOSED per-request (claim_message raises -> no send ever),
    # which is the safe direction; health stays up so the deploy is debuggable.
    try:
        ledger.init_db()
        cron.start_ticker()
    except Exception as e:  # noqa: BLE001
        log.error("LEDGER INIT FAILED - serving fail-closed, fix credentials: %s", e)
    log.info("Zillow pipeline v2 listening on :%s (dry_run=%s)", PORT, dry_run())
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
