"""Pure tests for the watchdog DM router (issue #74).

No network, no DB: the session returns canned members, both chat clients are
recorded fakes, and settings are pinned through monkeypatch (auto-restored).
"""

from app.config import settings
from app.integrations import notify
from app.integrations.webex_client import WebexRecipientError
from app.models.team import TeamMember


class FakeResult:
    def __init__(self, scalars=()):
        self._scalars = list(scalars)

    def scalars(self):
        return list(self._scalars)


class FakeSession:
    def __init__(self, members):
        self._members = members

    async def execute(self, stmt):
        return FakeResult(scalars=self._members)


def _member(chat_id, email="sarah@northwind.dev"):
    return TeamMember(name="Sarah Chen", email=email, telegram_chat_id=chat_id)


async def _run(monkeypatch, members, *, telegram_token="t", webex_token="", live=False,
               webex_fails_first=False):
    sent = []

    class FakeTelegram:
        def __init__(self, token):
            pass

        async def send_message(self, chat_id, text):
            sent.append(("telegram", chat_id))

    class FakeWebex:
        def __init__(self, token, base_url=None):
            self.calls = 0

        async def send_to_email(self, email, text):
            self.calls += 1
            if webex_fails_first and self.calls == 1:
                raise WebexRecipientError(400, "unknown person")
            sent.append(("webex", email))

    monkeypatch.setattr(notify, "TelegramClient", FakeTelegram)
    monkeypatch.setattr(notify, "WebexClient", FakeWebex)
    monkeypatch.setattr(settings, "telegram_bot_token", telegram_token)
    monkeypatch.setattr(settings, "webex_bot_token", webex_token)
    monkeypatch.setattr(settings, "webex_live", live)
    monkeypatch.setattr(settings, "webex_redirect_to", "")
    result = await notify.notify_members(FakeSession(members), "hello")
    return result, sent


async def test_member_with_both_channels_gets_one_telegram_dm_only(monkeypatch):
    result, sent = await _run(monkeypatch, [_member("42")], webex_token="x", live=True)
    assert result == {"sent": 1, "skipped": []}
    assert sent == [("telegram", "42")]


async def test_email_only_member_gets_one_webex_dm(monkeypatch):
    result, sent = await _run(monkeypatch, [_member(None)], webex_token="x", live=True)
    assert result == {"sent": 1, "skipped": []}
    assert sent == [("webex", "sarah@northwind.dev")]


async def test_synthesized_email_is_skipped(monkeypatch):
    result, sent = await _run(monkeypatch, [_member(None, "sarah@delivery.local")],
                              webex_token="x", live=True)
    assert result == {"sent": 0, "skipped": ["no_channel"]} and not sent


async def test_no_channel_configured_is_skipped(monkeypatch):
    result, sent = await _run(monkeypatch, [_member(None)])
    assert result == {"sent": 0, "skipped": ["no_channel"]} and not sent


async def test_webex_refusal_skips_that_member_and_keeps_going(monkeypatch):
    # Two email-only members; Webex refuses the first (no account), second goes out.
    members = [_member(None, "tom@northwind.dev"), _member(None, "sarah@northwind.dev")]
    result, sent = await _run(monkeypatch, members, telegram_token="", webex_token="x",
                              live=True, webex_fails_first=True)
    assert result == {"sent": 1, "skipped": ["not_on_webex"]}
    assert sent == [("webex", "sarah@northwind.dev")]
