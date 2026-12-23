"""Every renter-facing string in one place. Voice: warm, casual, exact-time
booking, soft application mention, full signature. No em dashes in body copy
(the signature's em dash is Alex's sanctioned brand exception)."""

import facts

APP_LINK = facts.APP_LINK

SIGNATURE = (
    "Alex Foley\n"
    "Realtor & Property Manager\n"
    "Boundless Real Estate Arizona — Team Leader\n"
    "Powered by Arizona Elite Properties  |  License SA662452000\n"
    "480-815-9313  |  alex@azfoleyhomes.com  |  @alex.e.foley\n"
    "2425 S Stearman Dr, Suite 120, Chandler, AZ 85286"
)

WINDOWS_BLOCK = (
    "   Mon, Wed, Fri: 10:00 AM to 6:30 PM\n"
    "   Tue, Thu: 10:00 AM to 3:00 PM\n"
    "   Sat, Sun: 10:00 AM to 2:00 PM\n"
)

QUESTION_ACK = (
    "Great question! I'm checking on that for you and will follow up with an "
    "answer shortly. In the meantime, let's get you set up to see the place.\n\n"
)


def _lead_block(ack, answer):
    """One optional lead-in: a direct standing-rule answer beats the generic
    ack; never both, never a separate second email."""
    if answer:
        return answer + "\n\n"
    return QUESTION_ACK if ack else ""


APP_LINE = f"You can start an application here whenever you're ready: {APP_LINK}"


def first_reply_fallback(first_name, address):
    """The first reply when the real one could not go out (review block,
    calendar down, nothing bookable). Fixed text, no scheduling claims, so it
    can't contradict the renter; Alex was pinged and follows up with times."""
    return (
        f"Hi {first_name},\n\n"
        f"Thanks for reaching out about {address}! Here's the application "
        f"whenever you're ready: {APP_LINK}\n\n"
        "I'm checking the calendar for you now and will follow up with tour "
        "times shortly.\n\n"
        f"{SIGNATURE}"
    )


def _app_tail(answer):
    """The soft application line, unless the lead-in already gave the link."""
    if answer and APP_LINK in answer:
        return ""
    return f" You can also start an application here whenever you're ready: {APP_LINK}"


def availability_ask(first_name, address, ack=False, answer=None, day=None):
    """Template 1 - first reply when no showing exists at the house. When the
    renter already named a day (rules.named_day_without_time), ask for a time
    on THAT day instead of 'what day and time' (Ashley 2026-10-24)."""
    if day:
        ask = (f"Thanks for reaching out about {address}! {day} works, I'd love to "
               f"get you in to see it.\n\n"
               f"What time on {day} is best for you, and when are you hoping to move? "
               "Here's when I have open (Phoenix time):\n\n")
    else:
        ask = (f"Thanks for reaching out about {address}! I'd love to get you in to see it.\n\n"
               "When are you hoping to move, and what day and time works to come take a look? "
               "Here's when I have open this week (Phoenix time):\n\n")
    return (
        f"Hi {first_name},\n\n"
        + _lead_block(ack, answer)
        + ask +
        f"{WINDOWS_BLOCK}\n"
        "Pick a time that works and I'll lock it in for you. Same-day tours are "
        "usually doable too if you give me a couple hours' notice."
        + _app_tail(answer) + "\n\n"
        "Looking forward to meeting you!\n\n"
        f"{SIGNATURE}"
    )


def offer_existing(first_name, address, when_human, ack=False, answer=None):
    """Template OE - consolidate-first: the house already has a showing."""
    return (
        f"Hi {first_name},\n\n"
        + _lead_block(ack, answer)
        + f"Thanks for reaching out about {address}! Great timing, we actually have "
        f"a showing already lined up there on {when_human} (Arizona time). "
        "Any chance you could make that one? I can add you right in.\n\n"
        "If that time doesn't work, no problem at all. Just tell me what day and "
        "time works for you and I'll get you set up. Here's when I have open this "
        "week (Phoenix time):\n\n"
        f"{WINDOWS_BLOCK}\n"
        + (_app_tail(answer).strip() + "\n\n" if _app_tail(answer) else "")
        + "Looking forward to meeting you!\n\n"
        f"{SIGNATURE}"
    )


def _gate_line(gate_code):
    """Community gate code from the property's fact sheet (Alex 2026-12-05, Night
    Glow: "include the gate code" the owner texted). Empty when none."""
    return f"   Gate code: {gate_code}\n" if gate_code else ""


def booking_confirmation(first_name, address, when_human, agent_name, gate_code=None):
    """Template 3 - slot booked (new event or folded into an existing one).
    TRIPWIRE: responder's legacy-thread reconstruction greps "You're all set"
    from sent mail - if that phrase changes here, update route_message's
    reconstruction block too."""
    meet = "I'll meet you there" if agent_name == "Alex Foley" \
        else f"{agent_name} will meet you there"
    return (
        f"Hi {first_name},\n\n"
        f"You're all set! I've got you booked for {address} at:\n\n"
        f"   {when_human} (Arizona time)\n"
        f"{_gate_line(gate_code)}\n"
        f"{meet}, so come on by at that time. If something comes up or you need a "
        "different time, just let me know and I'll get you rescheduled.\n\n"
        "You can also start an application here whenever you're ready: "
        f"{APP_LINK}\n\n"
        "See you then!\n\n"
        f"{SIGNATURE}"
    )


def snap_offer(first_name, address, when_human, their_when_human):
    """Adjacency snap (Alex 2026-08-30, "we always try and consolidate"): the
    renter proposed a valid time within an hour of an existing showing at the
    same house. One convenience-framed offer of the existing slot, their own
    time explicitly kept on the table so declining costs nothing."""
    return (
        f"Hi {first_name},\n\n"
        f"{their_when_human} can work! One easier option first: we already have a "
        f"showing lined up at {address} at {when_human}, just a few minutes "
        "different. Want to hop on that one instead? You'd get the full "
        "walkthrough either way.\n\n"
        f"If {their_when_human} fits your day better, no problem at all, just say "
        "so and I'll lock yours in.\n\n"
        f"{SIGNATURE}"
    )


def counter_proposal(first_name, slots_human, reason=None):
    """Template 4 - their time doesn't work; offer the nearest valid slots.
    `reason` is one plain sentence on why their time can't be booked (Alex
    2026-11-08: counters without a why were blocked by the review gate)."""
    lines = "\n".join(f"   {s} (Arizona time)" for s in slots_human)
    why = (f"{reason} Here's what I can do instead:" if reason else
           "That time doesn't quite work on my end, but here are a couple "
           "that do:")
    return (
        f"Hi {first_name},\n\n"
        f"Thanks for sending that over! {why}\n\n"
        f"{lines}\n\n"
        "Let me know which one works and I'll lock it in.\n\n"
        f"{SIGNATURE}"
    )


def counter_existing(first_name, address, their_when_human, when_human,
                     reason=None):
    """Consolidate before countering (Alex 2026-11-04, Kylinn/Marigold): the
    renter's own time can't work, but the house already has a showing that
    day. Offer it plainly, and keep the door open for another time."""
    why = (f"{reason} We" if reason else
           f"The time you asked for ({their_when_human}) won't work on my end, "
           "but we")
    return (
        f"Hi {first_name},\n\n"
        f"Thanks for getting back to me! {why} already have a showing "
        f"lined up at {address} {when_human} (Arizona time). Can you make that "
        "one? Just say the word and I'll add you in.\n\n"
        "If that doesn't fit, send me another day and an exact time and I'll get "
        "you set up.\n\n"
        f"{SIGNATURE}"
    )


def offer_existing_reply(first_name, when_human):
    """Reply-stage consolidate-first (added 2026-08-22, Jamie/Redfield):
    renter asked vaguely ("today?", "Saturday?") and the house already has
    upcoming showing(s) - push the exact time(s) instead of generic windows.
    `when_human` is pre-joined by the caller ("today, Friday, at 11:00 AM
    or at 1:00 PM")."""
    return (
        f"Hi {first_name},\n\n"
        f"Good timing! We actually have a showing already set up {when_human} "
        "(Arizona time). Can you make that work? Just say the word and I'll "
        "add you right in.\n\n"
        "If not, no problem at all - send me a day and an exact time that "
        "works and I'll get you set up.\n\n"
        f"{SIGNATURE}"
    )


def propose_times(first_name, slots_human, today_closed=False, reason=None):
    """Concrete-slot offer for flexible/repeat vague renters (Alex 2026-08-23:
    never send the same ask twice; an 'anytime today' renter gets times, not
    a menu). slots_human: 1-2 formatted times. `reason` says why the day they
    named has nothing open (2026-11-05: a Sunday ask got Monday times with no
    why, and the review blocked it)."""
    lines = "\n".join(f"   {s} (Arizona time)" for s in slots_human)
    if today_closed:
        opener = ("Today's showing window has wrapped up on my end, but here's "
                  "the very next opening I have:")
    elif reason:
        opener = (f"{reason} Here are the next openings I have:"
                  if len(slots_human) > 1 else
                  f"{reason} Here's the next opening I have:")
    else:
        opener = "Let's make this easy - here's what I can do:"
    neither = "neither works" if len(slots_human) > 1 else "that doesn't work"
    return (
        f"Hi {first_name},\n\n"
        f"{opener}\n\n"
        f"{lines}\n\n"
        f"Say the word and I'll lock it in for you. If {neither}, send me "
        "a day and time and I'll make it happen.\n\n"
        f"{SIGNATURE}"
    )


def windows_ask(first_name):
    """Vague time ('sometime this weekend') - ask for an exact time."""
    return (
        f"Hi {first_name},\n\n"
        "Happy to get that set up! What exact day and time works best for you? "
        "Here's what I have open (Phoenix time):\n\n"
        f"{WINDOWS_BLOCK}\n"
        "Give me a specific time and I'll lock it in.\n\n"
        f"{SIGNATURE}"
    )


def leased_reply(first_name, address):
    # TRIPWIRE: reconstruction greps "has been rented"/"no longer available"
    # from sent mail - changing this copy requires updating route_message.
    return (
        f"Hi {first_name},\n\n"
        f"Thanks for reaching out about {address}! I'm sorry to say that home has "
        "been rented and is no longer available.\n\n"
        "Best of luck with your search!\n\n"
        f"{SIGNATURE}"
    )


def reschedule_after_cancel(first_name, reason_given=False, next_when=None):
    # Protocol (Alex 2026-08-05): calendar cleared first, then ask WHY they
    # canceled, then invite a rebook - the why tells us if the lead is dead.
    # Refined 2026-08-22 (Jamie, dead car battery): when the renter already
    # SAID why, asking "did something change?" reads like we didn't read
    # their message - acknowledge and skip the why. And when another showing
    # at the home is already on the calendar, offer that exact time first.
    if reason_given:
        # No bolted-on well-wishes: "hope everything gets sorted" reads wrong
        # against half the reasons renters actually give (audit 8/25).
        opener = ("No worries at all, thanks for letting me know - I've taken "
                  "it off the calendar.")
        why = ""
    else:
        opener = ("No problem at all, thanks for the heads up! I've taken it "
                  "off the calendar.")
        why = ("Was it just a timing thing, or did something change on your "
               "end? ")
    if next_when:
        rebook = (f"Good news - we'll be showing the home again {next_when} "
                  "(Arizona time), so just say the word and I'll put you back "
                  "in for that one. Or send me any other day and time that "
                  "works and I'll get you rebooked. Here's what I have open "
                  "(Arizona time):\n\n")
    else:
        rebook = ("If you'd still like to see the home, send me a day and "
                  "time that works and I'll get you rebooked. Here's what I "
                  "have open (Arizona time):\n\n")
    return (
        f"Hi {first_name},\n\n"
        f"{opener}\n\n"
        f"{why}{rebook}"
        f"{WINDOWS_BLOCK}\n"
        f"{SIGNATURE}"
    )


def stale_nudge(first_name, address):
    return (
        f"Hi {first_name},\n\n"
        f"Just checking back in about {address}. Still happy to get you in for a "
        "tour, and same-day usually works too. What day and time is good for you?\n\n"
        f"{SIGNATURE}"
    )


def apply_first(first_name):
    """Negotiation reply - ONE ACK EVER, never 'pass it to the owner'."""
    return (
        f"Hi {first_name},\n\n"
        "Totally understand wanting the best number! The owner only considers "
        "offers from screened applicants, so the first step is getting an "
        f"application in: {APP_LINK}\n\n"
        "Once you're approved, your offer goes to the owner formally. In the "
        "meantime I'd love to get you in to see the place. What day and time works?\n\n"
        f"{SIGNATURE}"
    )


def as_is_reply(first_name):
    """Modification requests (turf, paint, appliance swaps): home offered as-is."""
    return (
        f"Hi {first_name},\n\n"
        "Good question! The home is offered just as you see it, so we aren't "
        "able to make changes or additions. If it works for you as-is, I'd love "
        "to get you in for a look. What day and time is good?\n\n"
        f"{SIGNATURE}"
    )


def floor_plan_reply(first_name):
    return (
        f"Hi {first_name},\n\n"
        "We don't have floor plans or room measurements available for this one, "
        "so the best way to get a feel for the space is to come see it in person. "
        "What day and time works for you?\n\n"
        f"{SIGNATURE}"
    )


def fair_housing_steer(first_name):
    """Neighbors/area/schools questions: steer to visiting + public resources."""
    return (
        f"Hi {first_name},\n\n"
        "That's the kind of thing that's best to get a feel for yourself. I'd "
        "recommend visiting the neighborhood at a few different times of day and "
        "checking public resources online. Happy to get you in to see the home "
        "itself, though. What day and time works?\n\n"
        f"{SIGNATURE}"
    )


def checking_with_owner(first_name):
    """Property question we can't answer from the fact sheet."""
    return (
        f"Hi {first_name},\n\n"
        "Great question! Let me check on that and get right back to you. In the "
        "meantime, want to lock in a time to see the place? Here's what's open "
        "(Phoenix time):\n\n"
        f"{WINDOWS_BLOCK}\n"
        f"{SIGNATURE}"
    )


def approved_answer(first_name, body):
    """Alex's own words, approved via Poke - wrapped in greeting + signature
    only. No bot framing, no bolted-on tour pitch."""
    return (
        f"Hi {first_name},\n\n"
        f"{body.strip()}\n\n"
        f"{SIGNATURE}"
    )


def voucher_hold(first_name):
    """Housing voucher / Section 8 question: Alex's exact holding line in the
    usual greeting and signature, and nothing else (Alex 2026-12-06, "No
    matter what"; broker-approved). The wording lives in facts.py; never add a
    tour pitch, a yes, a no, or a word about income or the law here."""
    return (
        f"Hi {first_name},\n\n"
        f"{facts.VOUCHER_HOLD_LINE}\n\n"
        f"{SIGNATURE}"
    )


def fact_answer(first_name, answer_line):
    """Answer drawn from the property fact sheet (one to two short sentences,
    already composed by the caller from sheet facts)."""
    return (
        f"Hi {first_name},\n\n"
        f"{answer_line}\n\n"
        f"{SIGNATURE}"
    )


def _meet_line(agent_name):
    return "I'll meet you there" if agent_name == "Alex Foley" \
        else f"{agent_name} will meet you there"


def showing_reminder_soon(first_name, address, when_human, agent_name, gate_code=None):
    """The one reminder, sent about three hours out. It ASKS rather than
    announces: the point is to catch the renter who has quietly moved on before
    an agent drives across the valley. Worded apart from booking_confirmation so
    the pre-send review gate does not read it as a verbatim repeat."""
    return (
        f"Hi {first_name},\n\n"
        "Your tour is coming up today:\n\n"
        f"   {when_human} (Arizona time)\n"
        f"   {address}\n"
        f"{_gate_line(gate_code)}\n"
        f"{_meet_line(agent_name)}. Are you still able to make it? Just a yes "
        "or no so nobody ends up waiting around. If something came up, no "
        "problem at all, I'll get you on the calendar another time.\n\n"
        f"{SIGNATURE}"
    )
