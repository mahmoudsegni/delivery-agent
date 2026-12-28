"""Pure tests for the Slack Web API client (issues #110, #111).

Same philosophy as test_groq_retry: no network, no DB — ``httpx.MockTransport``
records every call and answers with a queued response.
"""

import json

import httpx
import pytest

from app.config import settings
from app.integrations.slack_client import SlackClient, SlackError, SlackRecipientError


def mount(monkeypatch, *, live=True, reply=None, by_path=None, redirect=""):
    """A client on a recording transport; ``live`` flips the fail-closed gate,
    ``redirect`` pins test mode (``SLACK_REDIRECT_TO``).

    ``by_path`` answers per method (keyed by the last URL segment) and falls
    back to ``reply`` / the default, so single-call tests stay one-liners.
    """
    monkeypatch.setattr(settings, "slack_live", live)
    monkeypatch.setattr(settings, "slack_redirect_to", redirect)
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({
            "method": request.method,
            "url": str(request.url),
            "json": json.loads(request.content) if request.content else None,  # a GET has no body
            "auth": request.headers.get("Authorization"),  # a response_url call carries no token
        })
        return (by_path or {}).get(request.url.path.rsplit("/", 1)[-1]) or reply or httpx.Response(
            200, json={"ok": True, "ts": "1.2"}
        )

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


# The two answers a DM needs: the lookup finds U1, the open returns D1.
DM_ANSWERS = {
    "users.lookupByEmail": httpx.Response(200, json={"ok": True, "user": {"id": "U1"}}),
    "conversations.open": httpx.Response(200, json={"ok": True, "channel": {"id": "D1"}}),
}


async def test_send_to_email_looks_up_opens_the_dm_and_posts(monkeypatch):
    client, calls = mount(monkeypatch, by_path=DM_ANSWERS)
    body = await client.send_to_email("sarah@northwind.dev", "hi")
    assert body == {"ok": True, "ts": "1.2"}
    assert [(c["url"].rsplit("/", 1)[-1], c["json"]) for c in calls] == [
        ("users.lookupByEmail", {"email": "sarah@northwind.dev"}),
        ("conversations.open", {"users": "U1"}),
        ("chat.postMessage", {"channel": "D1", "text": "hi"}),
    ]


async def test_send_to_email_unknown_user_stops_after_the_lookup(monkeypatch):
    client, calls = mount(
        monkeypatch, reply=httpx.Response(200, json={"ok": False, "error": "users_not_found"})
    )
    with pytest.raises(SlackRecipientError) as info:
        await client.send_to_email("sarah@northwind.dev", "hi")
    assert info.value.body == "users_not_found" and len(calls) == 1


async def test_send_to_email_not_live_makes_no_calls(monkeypatch):
    client, calls = mount(monkeypatch, live=False)
    with pytest.raises(SlackRecipientError):
        await client.send_to_email("sarah@northwind.dev", "hi")
    assert calls == []


async def test_redirect_sends_every_dm_to_the_tester_without_live(monkeypatch):
    tester = "tester@northwind.dev"
    client, calls = mount(monkeypatch, live=False, redirect=tester, by_path=DM_ANSWERS)
    await client.send_to_email("sarah@northwind.dev", "hi")
    label = "🧪 _Test mode — meant for sarah@northwind.dev_\n\nhi"
    assert [(c["url"].rsplit("/", 1)[-1], c["json"]) for c in calls] == [
        ("users.lookupByEmail", {"email": tester}),
        ("conversations.open", {"users": "U1"}),
        ("chat.postMessage", {"channel": "D1", "text": label}),
    ]


async def test_redirect_leaves_channel_posts_blocked_and_the_tester_unlabelled(monkeypatch):
    tester = "tester@northwind.dev"
    client, calls = mount(monkeypatch, live=False, redirect=tester)
    with pytest.raises(SlackRecipientError):
        await client.post_message("C1", "hi")
    assert calls == []
    client, calls = mount(monkeypatch, live=False, redirect=tester, by_path=DM_ANSWERS)
    await client.send_to_email(tester, "hi")
    assert calls[-1]["json"] == {"channel": "D1", "text": "hi"}


HOOK_URL = "https://hooks.slack.com/actions/A1/2/xyz"


async def test_get_email_is_a_bearer_get_without_the_live_gate(monkeypatch):
    client, calls = mount(
        monkeypatch,
        live=False,
        by_path={
            "users.info": httpx.Response(
                200, json={"ok": True, "user": {"id": "U1", "profile": {"email": "sarah@northwind.dev"}}}
            )
        },
    )
    assert await client.get_email("U1") == "sarah@northwind.dev"
    assert calls == [{
        "method": "GET",
        "url": "https://slack.com/api/users.info?user=U1",
        "json": None,
        "auth": "Bearer xoxb-test",
    }]


async def test_get_email_without_an_email_is_empty_and_a_failed_lookup_raises(monkeypatch):
    client, _ = mount(
        monkeypatch, reply=httpx.Response(200, json={"ok": True, "user": {"id": "U1", "profile": {}}})
    )
    assert await client.get_email("U1") == ""
    client, _ = mount(monkeypatch, reply=httpx.Response(200, json={"ok": False, "error": "user_not_found"}))
    with pytest.raises(SlackError):
        await client.get_email("U1")


async def test_respond_posts_to_the_response_url_without_a_token(monkeypatch):
    client, calls = mount(monkeypatch, live=False)
    await client.respond(HOOK_URL, {"replace_original": True, "text": "ok"})
    assert calls == [{"method": "POST", "url": HOOK_URL, "json": {"replace_original": True, "text": "ok"},
                      "auth": None}]
    client, _ = mount(monkeypatch, live=False, reply=httpx.Response(500, text="boom"))
    with pytest.raises(SlackError) as info:
        await client.respond(HOOK_URL, {"text": "ok"})
    assert info.value.status_code == 500


async def test_open_view_posts_views_open_and_the_live_gate_applies(monkeypatch):
    view = {"type": "modal", "title": {"type": "plain_text", "text": "Deny #00000001"}}
    client, calls = mount(monkeypatch, by_path={"views.open": httpx.Response(200, json={"ok": True})})
    await client.open_view("TRIGGER1", view)
    assert calls == [{
        "method": "POST",
        "url": "https://slack.com/api/views.open",
        "json": {"trigger_id": "TRIGGER1", "view": view},
        "auth": "Bearer xoxb-test",
    }]
    client, calls = mount(monkeypatch, live=False)
    with pytest.raises(SlackRecipientError):
        await client.open_view("TRIGGER1", view)
    assert calls == []

