"""Pure tests for the Slack Web API client (issue #110).

Same philosophy as test_groq_retry: no network, no DB — ``httpx.MockTransport``
records every call and answers with a queued response.
"""

import json

import httpx
import pytest

from app.config import settings
from app.integrations.slack_client import SlackClient, SlackError, SlackRecipientError


def mount(monkeypatch, *, live=True, reply=None):
    """A client on a recording transport; ``live`` flips the fail-closed gate."""
    monkeypatch.setattr(settings, "slack_live", live)
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({
            "method": request.method,
            "url": str(request.url),
            "json": json.loads(request.content),
            "auth": request.headers["Authorization"],
        })
        return reply or httpx.Response(200, json={"ok": True, "ts": "1.2"})

    return SlackClient("xoxb-test", transport=httpx.MockTransport(handler)), calls


async def test_post_message_hits_chat_post_message(monkeypatch):
    client, calls = mount(monkeypatch)
    body = await client.post_message("C1", "hi")
    assert body == {"ok": True, "ts": "1.2"}
    assert calls == [{
        "method": "POST",
        "url": "https://slack.com/api/chat.postMessage",
        "json": {"channel": "C1", "text": "hi"},
        "auth": "Bearer xoxb-test",
    }]


@pytest.mark.parametrize("error,exc", [
    ("channel_not_found", SlackRecipientError),
    ("not_in_channel", SlackRecipientError),
    ("invalid_auth", SlackError),
])
async def test_ok_false_splits_recipient_from_other_errors(monkeypatch, error, exc):
    client, _ = mount(monkeypatch, reply=httpx.Response(200, json={"ok": False, "error": error}))
    with pytest.raises(exc) as info:
        await client.post_message("C1", "hi")
    assert info.value.body == error
    assert type(info.value) is exc  # invalid_auth is the plain class, never the permanent subclass


async def test_http_429_is_a_plain_slack_error(monkeypatch):
    client, _ = mount(monkeypatch, reply=httpx.Response(429, text="slow down"))
    with pytest.raises(SlackError) as info:
        await client.post_message("C1", "hi")
    assert info.value.status_code == 429 and type(info.value) is SlackError


async def test_not_live_blocks_before_any_http(monkeypatch):
    client, calls = mount(monkeypatch, live=False)
    with pytest.raises(SlackRecipientError) as info:
        await client.post_message("C1", "hi")
    assert info.value.status_code == 403 and calls == []
