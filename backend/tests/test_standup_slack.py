"""Pure tests for the Slack branch of the standup DMs (issue #119).

No network, no DB: the Webex helper is replaced by a canned outcome and the
Telegram / Slack clients by one recorder; settings are pinned through
monkeypatch. ``_deliver_to_member`` is called directly.
"""

import logging

import httpx
import pytest

from app.config import settings
from app.integrations.slack_client import SlackRecipientError
from app.models.team import TeamMember
from app.tasks import standup_tasks

SARAH = TeamMember(id="m1", name="Sarah Chen", email="sarah@northwind.dev")
LINKED = TeamMember(id="m2", name="Sarah Chen", email=SARAH.email, telegram_chat_id="42")


def _wire(monkeypatch, *, webex, slack="", telegram="", redirect=""):
    """Webex helper canned, clients recorded, tokens pinned. Returns the recorder."""
    sent = []

    class Recorder:
        def __init__(self, token):
            pass

        async def send_message(self, chat_id, text):  # Telegram
            sent.append((chat_id, text))

        async def send_to_email(self, email, text):  # Slack
            sent.append((email, text))

    async def fake_webex(member, text):
        return webex

    for key, value in {"slack_bot_token": slack, "telegram_bot_token": telegram}.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "slack_redirect_to", redirect)
    monkeypatch.setattr(standup_tasks, "_deliver_to_member_webex", fake_webex)
    monkeypatch.setattr(standup_tasks, "TelegramClient", Recorder)
    monkeypatch.setattr(standup_tasks, "SlackClient", Recorder)
    return sent


async def test_webex_refused_the_slack_dm_goes_out(monkeypatch):
    sent = _wire(monkeypatch, webex={"skipped": "not_on_webex"}, slack="xoxb-test")
    assert await standup_tasks._deliver_to_member(SARAH, "Hello") == {"sent": True}
    assert sent == [(SARAH.email, "Hello")]


async def test_the_dm_is_slack_mrkdwn(monkeypatch):
    sent = _wire(monkeypatch, webex={"skipped": "webex_not_configured"}, slack="xoxb-test")
    await standup_tasks._deliver_to_member(
        SARAH,
        "👉 [Post your update here](http://lan:3002/?standup=r1&member=m1) — **takes 30 seconds**",
    )
    assert sent == [
        (SARAH.email, "👉 <http://lan:3002/?standup=r1&member=m1|Post your update here> — *takes 30 seconds*")
    ]


async def test_webex_or_a_linked_telegram_chat_win_over_slack(monkeypatch):
    sent = _wire(monkeypatch, webex={"sent": True}, slack="xoxb-test", telegram="t")
    assert await standup_tasks._deliver_to_member(SARAH, "Hello") == {"sent": True}
    assert sent == []  # Webex delivered: Slack is never asked
    assert await standup_tasks._deliver_to_member(LINKED, "Hello") == {"sent": True}
    assert sent == [("42", "Hello")]  # and a linked Telegram chat beats both


async def test_a_slack_refusal_is_skipped_not_retried(monkeypatch):
    sent = _wire(monkeypatch, webex={"skipped": "webex_not_configured"}, slack="xoxb-test")

    class Refusing:
        def __init__(self, token):
            pass

        async def send_to_email(self, email, text):
            raise SlackRecipientError(404, "users_not_found")

    monkeypatch.setattr(standup_tasks, "SlackClient", Refusing)
    assert await standup_tasks._deliver_to_member(SARAH, "Hello") == {"skipped": "not_on_slack"}
    assert sent == []


async def test_a_telegram_refusal_is_skipped_not_retried(monkeypatch, caplog):
    _wire(monkeypatch, webex={"skipped": "webex_not_configured"}, telegram="t")

    class Refusing:
        def __init__(self, token):
            pass

        async def send_message(self, chat_id, text):
            # The real client's raise on Telegram's 400 / 403 answer.
            request = httpx.Request("POST", "https://api.telegram.org/botT/sendMessage")
            httpx.Response(400, request=request).raise_for_status()

    monkeypatch.setattr(standup_tasks, "TelegramClient", Refusing)
    with caplog.at_level(logging.WARNING, logger="app.tasks.standup_tasks"):
        outcome = await standup_tasks._deliver_to_member(LINKED, "Hello")
    assert outcome == {"skipped": "not_on_telegram"}
    (record,) = caplog.records  # exactly one warning
    message = record.getMessage()
    assert message.startswith("Standup DM skipped for sarah@northwind.dev") and "400" in message


async def test_telegram_unreachable_still_raises_so_the_task_retries(monkeypatch):
    _wire(monkeypatch, webex={"skipped": "webex_not_configured"}, telegram="t")

    class Down:
        def __init__(self, token):
            pass

        async def send_message(self, chat_id, text):
            raise httpx.ConnectError("telegram is down")

    monkeypatch.setattr(standup_tasks, "TelegramClient", Down)
    # Telegram down is not this member's fault: raise, so send_standup_question's
    # autoretry gets its three tries. Green on master by design.
    with pytest.raises(httpx.ConnectError):
        await standup_tasks._deliver_to_member(LINKED, "Hello")


async def test_a_synthesized_email_is_not_dmed(monkeypatch):
    sent = _wire(monkeypatch, webex={"skipped": "no_real_email"}, slack="xoxb-test")
    synthetic = TeamMember(id="m3", name="On Prem", email="sarah@delivery.local")
    assert await standup_tasks._deliver_to_member(synthetic, "Hello") == {"skipped": "no_real_email"}
    assert sent == []


async def test_slack_test_mode_dms_a_synthesized_address_too(monkeypatch):
    sent = _wire(
        monkeypatch, webex={"skipped": "no_real_email"}, slack="xoxb-test", redirect="me@x.dev"
    )
    synthetic = TeamMember(id="m3", name="On Prem", email="sarah@delivery.local")
    assert await standup_tasks._deliver_to_member(synthetic, "Hello") == {"sent": True}
    assert sent == [(synthetic.email, "Hello")]  # the real client redirects


async def test_nothing_configured_keeps_the_reason_the_result_carried(monkeypatch):
    sent = _wire(monkeypatch, webex={"skipped": "webex_not_configured"})
    assert await standup_tasks._deliver_to_member(SARAH, "Hello") == {"skipped": "webex_not_configured"}
    assert sent == []
