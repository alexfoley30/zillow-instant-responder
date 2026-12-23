"""The second look must not block a booking over a weekday it got wrong.

2026-12-22, Kilah (1657 E Renegade Trl, thread 1a29fc885df6b955) asked for
"December 30th at 4:30pm". Her booking was held with "December 30, 2026 is a
Tuesday, not Wednesday". 12/30/2026 is a Wednesday, 4:30 is inside Wednesday's
hours, and Alex had to rescue it by hand.
"""

import json
import os
import sys
import types
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DRY_RUN", "true")

import llm  # noqa: E402

NOW = datetime(2026, 12, 22, 18, 43)
KILAH = ("December 30, 2026 is a Tuesday, not Wednesday, and falls outside the "
         "stated availability window (Tue 10 AM-3 PM).")


def _review(monkeypatch, verdict, reason):
    seen = {}

    class _Client:
        def __init__(self, **kw):
            self.messages = self

        def create(self, **kw):
            seen["prompt"] = kw["messages"][0]["content"]
            text = json.dumps({"verdict": verdict, "reason": reason})
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(type="text", text=text)])

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setitem(sys.modules, "anthropic",
                        types.SimpleNamespace(Anthropic=_Client))
    out = llm.review_reply("RENTER: Hello can we do December 30th at 4:30pm?",
                           "You're confirmed for Wednesday, December 30 at 4:30 PM",
                           "booking_new", now_phx=NOW)
    return out, seen["prompt"]


def test_kilah_wrong_weekday_block_now_sends(monkeypatch):
    out, prompt = _review(monkeypatch, "block", KILAH)
    assert out["verdict"] == "send"
    assert "Wed Dec 30" in prompt and "Tue Dec 22" in prompt


@pytest.mark.parametrize("reason", [
    "Renter said they cannot do Wednesday; offers Wednesday.",
    "December 30 is a Wednesday and the renter said weekends only.",
    "Repeats the previous message nearly verbatim.",
])
def test_real_blocks_still_block(monkeypatch, reason):
    out, _ = _review(monkeypatch, "block", reason)
    assert out == {"verdict": "block", "reason": reason}


def test_wrong_weekday_claim_reads_the_calendar():
    assert llm._wrong_weekday_claim("January 2nd is a Friday", NOW)   # Sat, 2027
    assert not llm._wrong_weekday_claim("January 2nd is a Saturday", NOW)
    assert not llm._wrong_weekday_claim("February 30 is a Monday", NOW)
    assert not llm._wrong_weekday_claim("", NOW)
