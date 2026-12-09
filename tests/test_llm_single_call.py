"""One structured Haiku call, two readers.

classify and the review gate each built their own client and unpacked their
own response; the copies had drifted on failure handling. _haiku_json is now
the only place that talks to the API, and each caller still owns what a
failure MEANS: classify falls back to regex, the review gate fails open.
"""
import sys
import types
from datetime import datetime

import llm

NOW = datetime(2026, 12, 9, 10, 0)


class _Resp:
    def __init__(self, text):
        self.content = [types.SimpleNamespace(type="text", text=text)]


def _fake_anthropic(monkeypatch, text=None, boom=None):
    seen = {}

    class _Messages:
        def create(self, **kw):
            seen.update(kw)
            if boom:
                raise RuntimeError(boom)
            return _Resp(text)

    class _Client:
        def __init__(self, **kw):
            seen["client_kwargs"] = kw
            self.messages = _Messages()

    monkeypatch.setitem(sys.modules, "anthropic",
                        types.SimpleNamespace(Anthropic=_Client))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    return seen


def test_no_key_short_circuits_both_readers(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setitem(sys.modules, "anthropic", None)  # touching it would raise
    assert llm.has_api_key() is False
    assert llm.review_reply("RENTER: hi", "body", "booking_new",
                            now_phx=NOW) == {"verdict": "send",
                                             "reason": "review-unavailable"}
    assert llm.classify_reply("tomorrow at 2pm", "", NOW)["_fallback"] is True


def test_classify_falls_back_to_regex_on_api_error(monkeypatch):
    _fake_anthropic(monkeypatch, boom="503")
    out = llm.classify_reply("Can I see it tomorrow at 2pm?", "", NOW)
    assert out["_fallback"] is True


def test_review_fails_open_on_api_error(monkeypatch):
    _fake_anthropic(monkeypatch, boom="503")
    assert llm.review_reply("RENTER: hi", "body", "booking_new",
                            now_phx=NOW) == {"verdict": "send",
                                             "reason": "review-error"}


def test_review_fails_open_on_unparseable_json(monkeypatch):
    _fake_anthropic(monkeypatch, text="not json")
    assert llm.review_reply("RENTER: hi", "body", "booking_new",
                            now_phx=NOW)["verdict"] == "send"


def test_review_fails_open_on_bad_verdict(monkeypatch):
    _fake_anthropic(monkeypatch, text='{"verdict": "maybe", "reason": "x"}')
    assert llm.review_reply("RENTER: hi", "body", "booking_new",
                            now_phx=NOW) == {"verdict": "send",
                                             "reason": "review-malformed"}


def test_both_readers_share_the_pin_and_their_own_schema(monkeypatch):
    seen = _fake_anthropic(monkeypatch, text='{"verdict": "send", "reason": "ok"}')
    llm.review_reply("RENTER: hi", "body", "booking_new", now_phx=NOW)
    assert seen["model"] == llm.MODEL
    assert seen["max_tokens"] == 256
    assert seen["output_config"]["format"]["schema"] is llm.REVIEW_SCHEMA
    assert seen["client_kwargs"]["timeout"] == 10.0

    seen = _fake_anthropic(monkeypatch, text='{"intent": "vague_time", '
                           '"time_candidates": [], "wants_same_day": false, '
                           '"question_text": null, "cancel_reason": null, '
                           '"constraints": [], "earliest_daily": null, '
                           '"latest_daily": null, "declined_times": []}')
    out = llm.classify_reply("sometime this weekend?", "", NOW)
    assert seen["model"] == llm.MODEL
    assert seen["max_tokens"] == 1536
    assert seen["output_config"]["format"]["schema"] is llm.SCHEMA
    assert out["intent"] == "vague_time" and "_fallback" not in out
