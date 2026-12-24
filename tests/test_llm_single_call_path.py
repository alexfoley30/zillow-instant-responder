"""Both Haiku calls go through one wrapper.

classify and review each used to build their own anthropic client, timeout,
retry count and "first text block -> json.loads" step. Two copies of an API
wrapper drift: a timeout or SDK-shape fix lands in one and not the other.
This pins the single call path, and pins that the callers still disagree
about what a FAILURE means (classify falls back to regex, review fails open),
because that difference is the part that is genuinely not shared.
"""

import os
import sys
import types
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DRY_RUN", "true")

import llm  # noqa: E402

NOW = datetime(2026, 12, 22, 18, 43)


def test_both_entry_points_use_the_shared_wrapper(monkeypatch):
    seen = []
    monkeypatch.setattr(llm, "_structured_call",
                        lambda prompt, schema, max_tokens, what: seen.append(
                            (schema is llm.SCHEMA, max_tokens)) or None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    llm._api_call("Friday at 2pm?", "RENTER: Friday at 2pm?", NOW)
    llm.review_reply("RENTER: hi", "Hi there,", "availability_ask", now_phx=NOW)
    assert seen == [(True, 1536), (False, 256)]


def _broken_sdk(monkeypatch):
    """An SDK that raises, so _structured_call returns None for both callers."""
    class _Client:
        def __init__(self, **kw):
            self.messages = self

        def create(self, **kw):
            raise RuntimeError("overloaded")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setitem(sys.modules, "anthropic",
                        types.SimpleNamespace(Anthropic=_Client))


def test_classify_falls_back_to_regex_when_the_call_fails(monkeypatch):
    _broken_sdk(monkeypatch)
    out = llm.classify_reply("I can't make it, please cancel", "", NOW)
    assert out["intent"] == "cancellation"
    assert out["_fallback"] is True


def test_review_fails_open_when_the_call_fails(monkeypatch):
    _broken_sdk(monkeypatch)
    out = llm.review_reply("RENTER: hi", "Hi there,", "availability_ask",
                           now_phx=NOW)
    assert out == {"verdict": "send", "reason": "review-error"}


@pytest.mark.parametrize("payload", ["not json", '{"verdict": "maybe"}'])
def test_review_fails_open_on_junk_too(monkeypatch, payload):
    class _Client:
        def __init__(self, **kw):
            self.messages = self

        def create(self, **kw):
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(type="text", text=payload)])

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setitem(sys.modules, "anthropic",
                        types.SimpleNamespace(Anthropic=_Client))
    out = llm.review_reply("RENTER: hi", "Hi there,", "availability_ask",
                           now_phx=NOW)
    assert out["verdict"] == "send"
    assert out["reason"] in ("review-error", "review-malformed")
