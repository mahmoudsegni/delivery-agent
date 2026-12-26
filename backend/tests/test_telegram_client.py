"""Pure tests for the Telegram Bot API client (issue #186).

Same philosophy as test_slack_client: no network, no DB — ``httpx.MockTransport``
records every call (URL, JSON body, the per-call read timeout) and answers a
queued response.
"""

import json

import httpx
import pytest

from app.integrations.telegram_client import TelegramClient

BOT = "https://api.telegram.org/bot123:ABC"
OK = {"ok": True, "result": {"message_id": 7}}


def mount(*, reply=None, **kwargs):
    """A client on a recording transport; ``reply`` overrides the 200 answer."""
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "method": request.method,
                "url": str(request.url),
                "json": json.loads(request.content),
                "read_timeout": request.extensions["timeout"]["read"],
            }
        )
        return reply or httpx.Response(200, json=OK)

    return TelegramClient("123:ABC", transport=httpx.MockTransport(handler), **kwargs), calls


async def test_send_message_posts_chat_id_and_text():
    client, calls = mount()
    assert (
        await client.send_message(4111, "hi") == OK
    )  # callers read `result` themselves, or nothing
    assert calls == [
        {
            "method": "POST",
            "url": f"{BOT}/sendMessage",
            "json": {"chat_id": 4111, "text": "hi"},  # an int chat id rides as an int
            "read_timeout": 35.0,
        }
    ]


async def test_reply_markup_rides_only_when_given():
    client, calls = mount()
    await client.send_message(4111, "hi", reply_markup={"inline_keyboard": []})
    await client.send_message(4111, "again")
    assert [c["json"] for c in calls] == [
        {"chat_id": 4111, "text": "hi", "reply_markup": {"inline_keyboard": []}},
        {"chat_id": 4111, "text": "again"},
    ]


async def test_a_custom_timeout_and_base_url_reach_the_request():
    # A local Bot API server (telegram-bot-api) answers on its own base.
    client, calls = mount(base_url="http://localhost:8081", timeout=5.0)
    await client.send_message(4111, "hi")
    assert calls[0]["url"] == "http://localhost:8081/bot123:ABC/sendMessage"
    assert calls[0]["read_timeout"] == 5.0


async def test_a_non_2xx_raises_httpx_status_error():
    # notify.py's "DM skipped" warning keys on the raise.
    client, _ = mount(reply=httpx.Response(401, json={"ok": False}))
    with pytest.raises(httpx.HTTPStatusError):
        await client.send_message(4111, "hi")


async def test_answer_callback_query_posts_the_id():
    client, calls = mount()
    await client.answer_callback_query("cq-1")
    assert calls[0]["url"] == f"{BOT}/answerCallbackQuery"
    assert calls[0]["json"] == {"callback_query_id": "cq-1"}


async def test_get_updates_long_polls_with_the_offset_and_returns_result():
    # The client outwaits the server-side poll: read timeout = poll + 10.
    updates = [{"update_id": 99, "message": {"text": "hi"}}]
    client, calls = mount(reply=httpx.Response(200, json={"ok": True, "result": updates}))
    assert await client.get_updates(offset=99, timeout=30) == updates
    assert calls == [
        {
            "method": "POST",
            "url": f"{BOT}/getUpdates",
            "json": {"timeout": 30, "offset": 99},
            "read_timeout": 40.0,
        }
    ]


async def test_get_updates_a_non_2xx_raises_too():
    # run_polling's backoff keys on the exception: a 401 read as "no updates"
    # would spin on a dead token with no sleep between polls.
    client, _ = mount(reply=httpx.Response(401, json={"ok": False}))
    with pytest.raises(httpx.HTTPStatusError):
        await client.get_updates()


async def test_get_updates_without_an_offset_sends_only_the_timeout():
    client, calls = mount(reply=httpx.Response(200, json={"ok": True}))  # no `result` key
    assert await client.get_updates(timeout=30) == []
    assert calls[0]["json"] == {"timeout": 30}
