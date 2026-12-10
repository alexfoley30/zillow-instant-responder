"""gmail_client._post_json: one outbound JSON POST (maint, 2026-12-10).

The Composio execute, its send_updates retry and both Poke endpoints each
built their own Request/urlopen pair. The pinned TLS context on every one of
them is load-bearing (see test_trust_stores.py), so this pins the shape of
the single copy they now share.
"""
import json

import gmail_client


class _Resp:
    def __init__(self, body=b"{}"):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


def _capture(monkeypatch, body=b"{}"):
    seen = []

    def fake_urlopen(req, timeout=None, context=None):
        seen.append({"url": req.full_url, "method": req.get_method(),
                     "headers": dict(req.header_items()), "timeout": timeout,
                     "context": context,
                     "payload": json.loads(req.data.decode())})
        return _Resp(body() if callable(body) else body)

    monkeypatch.setattr(gmail_client.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_posts_json_with_the_pinned_tls_context(monkeypatch):
    seen = _capture(monkeypatch, b'{"ok": true}')
    out = gmail_client._post_json("https://example.invalid/x", {"a": 1},
                                  {"X-Thing": "y"}, timeout=5)
    assert json.loads(out) == {"ok": True}
    call = seen[0]
    assert call["method"] == "POST"
    assert call["payload"] == {"a": 1}
    assert call["timeout"] == 5
    assert call["context"] is gmail_client.TLS_CONTEXT
    assert call["headers"]["Content-type"] == "application/json"
    assert call["headers"]["X-thing"] == "y"


def test_errors_propagate_to_the_caller(monkeypatch):
    def boom(req, timeout=None, context=None):
        raise OSError("network down")

    monkeypatch.setattr(gmail_client.urllib.request, "urlopen", boom)
    try:
        gmail_client._post_json("https://example.invalid/x", {})
    except OSError:
        pass
    else:
        raise AssertionError("_post_json must not swallow a transport error")


def test_composio_send_updates_retry_reuses_the_same_headers(monkeypatch):
    """The string->boolean send_updates retry used to rebuild the request by
    hand; both attempts must carry the api key and the string must flip."""
    bodies = iter([
        json.dumps({"successful": False,
                    "error": "send_updates must be a boolean"}).encode(),
        json.dumps({"successful": True}).encode(),
    ])
    seen = _capture(monkeypatch, lambda: next(bodies))
    monkeypatch.setattr(gmail_client, "COMPOSIO_API_KEY", "k-123")
    res = gmail_client.composio_execute("GOOGLECALENDAR_CREATE_EVENT",
                                        {"send_updates": "none"})
    assert res == {"successful": True}
    assert len(seen) == 2
    assert [c["headers"]["X-api-key"] for c in seen] == ["k-123", "k-123"]
    assert seen[0]["payload"]["arguments"]["send_updates"] == "none"
    assert seen[1]["payload"]["arguments"]["send_updates"] is False


def test_poke_v2_sends_the_bearer_token_and_reports_success(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.setattr(gmail_client, "POKE_API_KEY", "poke-key")
    assert gmail_client.poke_ping("hello") is True
    assert seen[0]["url"] == gmail_client.POKE_V2_URL
    assert seen[0]["headers"]["Authorization"] == "Bearer poke-key"
    assert seen[0]["timeout"] == 10
    assert seen[0]["payload"] == {"message": "hello"}


def test_poke_falls_back_to_the_legacy_endpoint(monkeypatch):
    seen = _capture(monkeypatch, b'{"success": true}')
    monkeypatch.setattr(gmail_client, "POKE_API_KEY", "")
    monkeypatch.setattr(gmail_client, "POKE_ENDPOINT", "https://example.invalid/p")
    assert gmail_client.poke_ping("hello") is True
    assert seen[0]["url"] == "https://example.invalid/p"
    assert "Authorization" not in seen[0]["headers"]


def test_legacy_poke_honours_a_success_false_body(monkeypatch):
    _capture(monkeypatch, b'{"success": false}')
    monkeypatch.setattr(gmail_client, "POKE_API_KEY", "")
    monkeypatch.setattr(gmail_client, "POKE_ENDPOINT", "https://example.invalid/p")
    assert gmail_client.poke_ping("hello") is False
