"""Question routing: deterministic standing-rule router FIRST, fact sheets second.

v1 policy (approved plan): standing rules answer the bulk of real traffic with
canned templates; genuine property-specific questions go to NEEDS_HUMAN with
the "checking with the owner" reply + a needs-you Poke. LLM-composed fact
answers are a v1.1 upgrade, only if NEEDS_HUMAN volume annoys Alex.
"""

import re

# Standing rules (property-facts/README.md). Order matters: first hit wins.

# Nouns a business use must BIND TO before the sublease/business decline
# fires. The 8/25 audit proved the unbound version auto-declined "my mother
# uses home health aide visits" (an occupant's care needs - the exact
# fair-housing failure this rule's own comment forbids) and "I run a small
# business from my laptop". Re-renting terms (sublease/Airbnb/STR) stay
# unconditional - they are unambiguous. "corporate housing" was dropped
# entirely: a company-lease ask is a judgment call, so it escalates through
# the normal question path instead of auto-declining.
_PROP = r"(?:the|this|your|my|that) (?:home|house|property|place)"

# Housing voucher / Section 8 / housing assistance questions get Alex's exact
# holding line, once per thread, and nothing else on the subject (Alex
# 2026-12-06: "it's always 'On that property I need to check with the owner,
# I'll have to get back to you.' No matter what.", "that is what my broker has
# advised us to say as well"; 2026-12-07: the responder sends it on its own
# instead of pinging him for each one). First case: Night Glow, 2026-12-06,
# "Will you accept a voucher for this property?". Never reword it, never add
# a yes, a no, or anything about income or the law next to it.
VOUCHER_HOLD_LINE = ("On that property I need to check with the owner, I'll "
                     "have to get back to you.")

_VOUCHER_TERM = re.compile(
    r"\bvouchers?\b|\bsect?(?:ion)?\.?[\s-]*(?:8|eight)\b|"
    r"\bhousing (?:assistance|choice|authority|program|subsid\w+)\b|"
    r"\b(?:rental|rent) assistance\b|\bsubsidized (?:housing|rent)\b|"
    r"\bhcv\b|\bhud\b|\bvash\b", re.IGNORECASE)

# A voucher mention counts as a QUESTION when the message asks something: a
# "?" anywhere (the same test every other standing rule gets on a first
# message) or asking words, since plenty of renters skip the question mark
# ("do you accept section 8"). A bare statement ("I have a voucher, I'd like a
# tour") is not a question and keeps the reply it always got.
_ASKING = re.compile(
    r"\?|\b(?:do|does|did|will|would|can|could|is|are)\s+"
    r"(?:you|u|ya|y'?all|they|the\s+\w+|this|that|it|i|we)\b|"
    r"\baccept\w*\b|\btak(?:e|es|ing)\b|\ballow\w*\b|\bwork(?:s|ing)? with\b|"
    r"\bok(?:ay)? with\b|\bwonder\w*\b|\bcurious\b|"
    r"\b(?:want|wanted|need|needed|like) to know\b|\blet me know\b|"
    r"\b(?:if|whether) (?:you|u|they|the\s+\w+|this|that|it)\b", re.IGNORECASE)


def mentions_voucher(text: str) -> bool:
    return bool(_VOUCHER_TERM.search(text or ""))


def is_voucher_question(text: str) -> bool:
    """A renter asking whether a voucher / Section 8 / housing assistance works
    for the home. Links are dropped first: URL query strings carry "?"."""
    t = re.sub(r"https?://\S+", "", text or "")
    return bool(_VOUCHER_TERM.search(t) and _ASKING.search(t))


_RULES = [
    # voucher / Section 8: FIRST on purpose. "Do I qualify with Section 8?"
    # must never fall through to the requirements rule and its 3x-income line.
    ("voucher", _VOUCHER_TERM),
    # business operation / sublease / STR arbitrage: blanket brokerage decline
    # (Alex 2026-08-18, Tynisha at New Town asked about running a licensed
    # home-healthcare business from the property). The decline reason is ALWAYS
    # residential-use-only + named-tenants-only, applied uniformly - never the
    # nature of who would live there (fair-housing).
    ("no_business_sublease", re.compile(
        r"(?:sub-?let|sub-?lease|re-?rent|rental arbitrage|\barbitrage\b|"
        r"air ?bnb|\bvrbo\b|short[- ]term rental|operate out of|"
        r"(?:run|operat|start|open)\w*[^.\n]{0,40}"
        r"(?:business|facility|day ?care|child ?care|group home|care home|"
        r"assisted living|sober living|home[- ]?health)\w*[^.\n]{0,40}"
        r"(?:out of|from|at|in)\s+" + _PROP + r"|"
        r"(?:business|facility)[^.\n]{0,30}(?:out of|from|at)\s+" + _PROP + r"|"
        r"us(?:e|es|ing)\s+" + _PROP + r"[^.\n]{0,30}(?:as|for)\s[^.\n]{0,30}"
        r"(?:business|rental|air ?bnb|day ?care|facility|office)"
        r")", re.IGNORECASE)),
    # floor plans / dimensions / sqft-per-room: always "unavailable, come see it"
    ("floor_plan", re.compile(
        r"(floor ?plan|lay ?out|dimensions|measurements|how (big|large) is the "
        r"(bed|living|master|room)|room size|sq ?ft of)", re.IGNORECASE)),
    # negotiation is handled by intent, but catch question-phrased ones too
    ("apply_first", re.compile(
        r"(lower the (rent|price)|negotiat|take \$|accept \$|come down on|"
        r"any flexibility on (the )?(rent|price)|rent negotiable)", re.IGNORECASE)),
    # modifications: as-is. Word boundaries matter: an unanchored "add" matched
    # inside "address"/"additional" in relay boilerplate and misfired on 8 of 12
    # new inquiries during the 7/30-8/1 shadow soak.
    ("as_is", re.compile(
        r"\b(install|add|put in|replace|swap|change out|turf|fence in)\b|"
        # "lead paint" / "lead-based paint" is a disclosure question, not a
        # repaint request (Alex 2026-11-08).
        r"(?<!lead )(?<!lead-)(?<!lead based )(?<!lead-based )\bpaint\b|"
        r"can you (fix|update|upgrade)", re.IGNORECASE)),
    # approval requirements: blanket 3x-income answer (Alex 2026-08-05, Daliana)
    ("requirements", re.compile(
        r"\b(requirements?( to (get )?approved)?|qualifications?|qualify|"
        r"get approved|approval process|income requirement|"
        r"(bad|poor|low|not( so)? good|good income but).{0,20}credit|"
        r"credit (score|check|isn.?t|not))\b", re.IGNORECASE)),
    # virtual tours: never live - video walkthrough by text (Alex 2026-08-05)
    ("virtual_tour", re.compile(
        r"(virtual (tour|showing|walk.?through)|video (tour|call|chat|walk.?through)|"
        r"facetime|face time|live tour|tour (over|by) (video|phone)|"
        r"see it virtually|remote (tour|showing))", re.IGNORECASE)),
    # appliances: always included on Alex listings
    ("appliances", re.compile(
        r"(washer|dryer|fridge|refrigerator|appliances (included|come with)|"
        r"come[s]? with (a )?(washer|dryer|fridge))", re.IGNORECASE)),
    # fair housing: neighbors / demographics / schools quality / safety
    ("fair_housing", re.compile(
        r"(neighborhood safe|is it safe|crime|what are the neighbors|"
        r"good schools|school district (good|rating)|kind of people|"
        r"demographic|(area|neighborhood|part of town|community) (is )?safe|"
        r"safe (area|neighborhood|part of town|community|place to live)|"
        r"safe to live|(good|bad|nice|rough|sketchy) (area|neighborhood|part of town)|"
        r"(is|how is|how's) (the|this|that) (area|neighborhood) "
        r"(safe|good|bad|nice|rough|sketchy|okay|ok))", re.IGNORECASE)),
    # availability / earliest move-in: a home listed for rent is vacant "99.9%
    # of the time", so the answer is always "available now" (Alex 2026-11-04,
    # Sophia at Marigold: "when is the earliest move in date?"). Leased homes
    # never get here: the blocked-address guard stops them first. A renter
    # asking whether a LATER move-in works is not this question.
    ("move_in_now", re.compile(
        r"(earliest move|soonest (move|i can|we can)|"
        r"when (is|will) (it|the (home|house|unit|property)|this) (be )?(available|ready|vacant)|"
        r"when can (i|we) (move|get in)|"
        r"(still|currently|now) available|is (it|this|the (home|house|unit|property)) (still )?available|"
        r"available (date|now|immediately)|move[- ]?in (date )?(available|ready)|"
        r"when (is|'s) (it|the home|the house) (open|free))", re.IGNORECASE)),
    # application request: Zillow's "requested an application" button and plain
    # "can you send me an application?" get the link and a tour ask, never the
    # "Great question, checking on that" ack + needs-you ping (Trever, 250 W
    # Queen Creek #102, 2026-11-12; Alex: "why aren't we just giving him a link
    # to the application and setting up an appointment"). Last on purpose: a
    # pricing or move-in question in the same message keeps its own answer.
    ("application_request", re.compile(
        r"((send|text|email|share|give|get|have)( me| us)? (an? |the |your )?"
        r"(rental )?application|requested an application|application (link|form)|"
        r"link (to|for) (the )?appl(y|ication)|(how|where) (do|can|would) (i|we) apply|"
        r"(can|could|may) (i|we) apply|(ready|like|want|wanting) to apply|apply online)",
        re.IGNORECASE)),
]

APP_LINK = "https://www.arizonaeliteproperties.com/vacancies"
APPLICATION_LINE = f"Absolutely! Here's the application whenever you're ready: {APP_LINK}"

MOVE_IN_NOW_LINE = ("Yes, the home is available now, so you can move in as soon "
                    "as you're approved and the lease is signed.")

APPLIANCES_LINE = ("Yes, the refrigerator, washer, and dryer are all included "
                   "with the home.")

VIRTUAL_TOUR_LINE = ("We don't do live virtual tours, but I have a video "
                     "walkthrough of the home I can text you - what's the best "
                     "phone number to send it to?")

REQUIREMENTS_LINE = ("The main thing we look for is income of roughly 3x the "
                     "monthly rent - beyond that, credit isn't an automatic "
                     "yes or no on its own, and the exact requirements come "
                     "together through the application as a whole.")

# Short inline answers for merging into the FIRST reply (one send per inquiry,
# never a second standing-rule email - shadow soak 7/30-8/1 caught the double).
ANSWER_LINES = {
    "no_business_sublease": (
        "Thanks for asking upfront - unfortunately our brokerage doesn't "
        "allow that. Our leases are residential use only for the tenants "
        "named on the lease, so operating a business from the home or "
        "re-renting it (sublease, Airbnb, or short-term rental) isn't "
        "something we can accommodate."),
    "as_is": ("Good question - the home is offered just as you see it, so we "
              "aren't able to make changes or additions."),
    "floor_plan": ("On the floor plan - we don't have one available to send, "
                   "but you're welcome to come see the layout in person."),
    "appliances": APPLIANCES_LINE,
    "requirements": REQUIREMENTS_LINE,
    "virtual_tour": VIRTUAL_TOUR_LINE,
    "fair_housing": ("On your question - I have to stick to details about the "
                     "property itself, but I'm happy to tell you all about the home."),
    "move_in_now": MOVE_IN_NOW_LINE,
    "apply_first": ("On pricing - the best first step is getting an application "
                    "in; the owner reviews offers from applicants."),
    "application_request": APPLICATION_LINE,
    "voucher": VOUCHER_HOLD_LINE,
}


def standing_rule_for(question_text: str) -> str | None:
    """Return the rule key for a question, or None if no standing rule applies:
    voucher | floor_plan | apply_first | as_is | appliances | fair_housing ..."""
    if not question_text:
        return None
    for key, rx in _RULES:
        if rx.search(question_text):
            return key
    return None
