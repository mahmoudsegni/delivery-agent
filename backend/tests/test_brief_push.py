"""Pure tests for the morning brief push (issue #94).

No network, no DB: both chat clients in ``brief_tasks`` are replaced by
recorders and the transport settings are pinned through monkeypatch
(auto-restored).
"""

from types import SimpleNamespace

import pytest

from app.config import settings
from app.tasks import brief_tasks

TEXT = "☀️ **Morning brief — Sprint 2403**"
TG_TEXT = "☀️ Morning brief — Sprint 2403"


def configure(monkeypatch, *, telegram_token="", telegram_chats="", webex_token="", webex_targets="",
              slack_token="", slack_channel=""):
    monkeypatch.setattr(settings, "telegram_bot_token", telegram_token)
    monkeypatch.setattr(settings, "telegram_brief_chat_id", telegram_chats)
    monkeypatch.setattr(settings, "webex_bot_token", webex_token)
    monkeypatch.setattr(settings, "webex_brief_targets", webex_targets)
    monkeypatch.setattr(settings, "slack_bot_token", slack_token)
    monkeypatch.setattr(settings, "slack_brief_channel", slack_channel)


@pytest.fixture
def pushes(monkeypatch):
    """Unset every transport setting; the three clients become recorders.

    Yields a box with ``sent`` ({"webex": [(target, text)], "telegram": [...], "slack": [...]}),
    ``built`` (transports whose client was constructed) and ``failing``
    (transports whose sends raise).
    """
    configure(monkeypatch)

    def fake(transport):
        class Fake:
            def __init__(self, *args, **kwargs):
                box.built.append(transport)

            async def send(self, target, text):  # WebexClient
                self._record(target, text)

            async def send_message(self, chat_id, text):  # TelegramClient
                self._record(chat_id, text)

            async def post_message(self, channel, text):  # SlackClient
                self._record(channel, text)

            def _record(self, target, text):
                if transport in box.failing:
                    raise RuntimeError(f"{target} unreachable")
                box.sent[transport].append((target, text))

        return Fake

    box = SimpleNamespace(sent={"webex": [], "telegram": [], "slack": []}, built=[], failing=set())
    monkeypatch.setattr(brief_tasks, "WebexClient", fake("webex"))
    monkeypatch.setattr(brief_tasks, "TelegramClient", fake("telegram"))
    monkeypatch.setattr(brief_tasks, "SlackClient", fake("slack"))
    return box


async def test_push_sends_to_both_transports(monkeypatch, pushes):
    configure(monkeypatch, telegram_token="tg", telegram_chats="1, 2",
              webex_token="wx", webex_targets="room")
    result = await brief_tasks._push_text(TEXT, TG_TEXT)
    assert [t for t, _ in pushes.sent["telegram"]] == ["1", "2"]
    assert [t for t, _ in pushes.sent["webex"]] == ["room"]
    assert [text for _, text in pushes.sent["telegram"]] == [TG_TEXT, TG_TEXT]
    assert [text for _, text in pushes.sent["webex"]] == [TEXT]
    assert result == {"pushed": 3, "telegram": 2, "webex": 1, "slack": 0, "failed": []}


async def test_telegram_only_pushes(monkeypatch, pushes):
    configure(monkeypatch, telegram_token="tg", telegram_chats="1, 2")
    result = await brief_tasks._push_text(TEXT, TG_TEXT)
    assert result == {"pushed": 2, "telegram": 2, "webex": 0, "slack": 0, "failed": []}
    assert "webex" not in pushes.built


async def test_nothing_configured_skips(pushes):
    result = await brief_tasks._push_text(TEXT, TG_TEXT)
    assert result["pushed"] == 0 and result["skipped"]
    assert pushes.built == []


async def test_telegram_failure_does_not_block_webex(monkeypatch, pushes):
    configure(monkeypatch, telegram_token="tg", telegram_chats="1",
              webex_token="wx", webex_targets="room")
    pushes.failing.add("telegram")
    result = await brief_tasks._push_text(TEXT, TG_TEXT)
    assert result["pushed"] == 1 and result["webex"] == 1 and result["telegram"] == 0
    assert [text for _, text in pushes.sent["webex"]] == [TEXT]
    assert len(result["failed"]) == 1 and result["failed"][0].startswith("telegram: 1: ")


async def test_slack_push_is_fail_soft(monkeypatch, pushes):
    all_transports = dict(telegram_token="tg", telegram_chats="1, 2",
                          webex_token="wx", webex_targets="room", slack_token="sx", slack_channel="C1")
    configure(monkeypatch, **all_transports)
    result = await brief_tasks._push_text(TEXT, TG_TEXT)
    assert result == {"pushed": 4, "telegram": 2, "webex": 1, "slack": 1, "failed": []}
    assert pushes.sent["slack"] == [("C1", "☀️ *Morning brief — Sprint 2403*")]  # mrkdwn, not Webex markdown

    pushes.failing.add("slack")
    result = await brief_tasks._push_text(TEXT, TG_TEXT)
    assert result["pushed"] == 3 and result["slack"] == 0 and result["webex"] == 1 and result["telegram"] == 2
    assert len(result["failed"]) == 1 and result["failed"][0].startswith("slack: C1: ")
