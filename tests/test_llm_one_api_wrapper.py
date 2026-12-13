"""Both Haiku calls go through ONE wrapper.

classify_reply and review_reply each used to carry their own copy of the
client setup, and the copies drifted: the review one dated its prompt with
`datetime.utcnow() - timedelta(hours=7)`, a hand-rolled Arizona clock next to
rules.AZ_TZ. These pin the single wrapper and the Phoenix stamp.
"""

import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DRY_RUN", "true")

import llm  # noqa: E402
import rules  # noqa: E402


def _capture(monkeypatch, result):
    seen = []

    def fake(prompt, schema, max_tokens):
        seen.append({"prompt": prompt, "schema": schema,
                     "max_tokens": max_tokens})
        return result

    monkeypatch.setattr(llm, "_haiku_json", fake)
    return seen


def test_classify_goes_through_the_wrapper(monkeypatch):
    seen = _capture(monkeypatch, {"intent": "question", "question_text": "hi?"})
    out = llm.classify_reply("is it available?", "", datetime(2026, 12, 2, 9, 0))
    assert out["intent"] == "question"
    assert len(seen) == 1
    assert seen[0]["schema"] is llm.SCHEMA
    assert seen[0]["max_tokens"] == 1536
    assert "Wednesday, December 02, 2026" in seen[0]["prompt"]


def test_review_goes_through_the_same_wrapper(monkeypatch):
    seen = _capture(monkeypatch, {"verdict": "block", "reason": "contradicts"})
    out = llm.review_reply("RENTER: not 3pm", "come at 3pm", "counter",
                           now_phx=datetime(2026, 12, 2, 9, 0))
    assert out == {"verdict": "block", "reason": "contradicts"}
    assert len(seen) == 1
    assert seen[0]["schema"] is llm.REVIEW_SCHEMA
    assert seen[0]["max_tokens"] == 256
    assert "Wednesday, December 02, 2026" in seen[0]["prompt"]


def test_review_dates_its_prompt_in_phoenix_time(monkeypatch):
    seen = _capture(monkeypatch, {"verdict": "send", "reason": "ok"})
    llm.review_reply("RENTER: hi", "body", "counter")
    stamp = datetime.now(rules.AZ_TZ).strftime("%A, %B %d, %Y at %I:%M %p")
    assert stamp in seen[0]["prompt"]


def test_no_api_key_fails_open_as_unavailable(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out = llm.review_reply("RENTER: hi", "body", "counter")
    assert out == {"verdict": "send", "reason": "review-unavailable"}


def test_wrapper_failure_still_falls_back_to_regex(monkeypatch):
    def boom(prompt, schema, max_tokens):
        raise RuntimeError("api down")

    monkeypatch.setattr(llm, "_haiku_json", boom)
    out = llm.classify_reply("tomorrow at 2pm works", "",
                             datetime(2026, 12, 2, 9, 0))
    assert out["_fallback"] is True
    assert out["intent"] == "propose_time"
