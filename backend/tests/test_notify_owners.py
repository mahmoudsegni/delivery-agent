"""Pure tests for the blocker escalation DMs (issue #107).

Same philosophy as test_notify: no network, no DB — the session returns
canned members, both chat clients are recorded fakes, settings are pinned
through monkeypatch (auto-restored). Everything goes through ``execute`` so
the db hand-off is covered too (it swallows exceptions; the helper fails loud).
"""

from types import SimpleNamespace

from app.config import settings
from app.models.proposal import Proposal
from app.models.team import TeamMember
from app.services import proposal_executor
from app.services.proposal_executor import execute

SARAH, TOM = "sarah@northwind.dev", "tom@northwind.dev"


def _blocker(member="Sarah Chen", email=SARAH, item="PAY-42"):
    return {"member": member, "email": email, "item": item,
            "url": f"https://dev.azure.com/northwind/{item}", "title": "Payments",
            "description": "waiting on API key", "suggestedAction": "Ask infra for the key"}


def _proposal(*blockers):
    return Proposal(type="blocker_detection", state="approved",
                    content={"report": {"blockers": list(blockers)}})


class FakeSession:
    """AsyncSession stand-in: the chat-id lookup returns the linked members."""

    def __init__(self, members, log):
        self._members, self._log = members, log

    async def execute(self, stmt):
        self._log.append(stmt)
        return SimpleNamespace(scalars=lambda: list(self._members))


async def _run(monkeypatch, blockers, *, linked=((SARAH, "42"),), telegram_token="t",
               webex_token="", live=False, telegram_fails=(), no_db=False):
    tg, wx, lookups = [], [], []

    class FakeTelegram:
        def __init__(self, token):
            pass

        async def send_message(self, chat_id, text):
            if chat_id in telegram_fails:
                raise RuntimeError("boom")
            tg.append((chat_id, text))

    class FakeWebex:
        def __init__(self, token, base_url=None):
            pass

        async def send_to_email(self, email, text):
            wx.append((email, text))

    monkeypatch.setattr(proposal_executor, "TelegramClient", FakeTelegram)
    monkeypatch.setattr(proposal_executor, "WebexClient", FakeWebex)
    monkeypatch.setattr(settings, "telegram_bot_token", telegram_token)
    monkeypatch.setattr(settings, "webex_bot_token", webex_token)
    monkeypatch.setattr(settings, "webex_live", live)
    monkeypatch.setattr(settings, "webex_redirect_to", "")
    db = None if no_db else FakeSession(
        [TeamMember(name="Member", email=e, telegram_chat_id=c) for e, c in linked], lookups
    )
    proposal = _proposal(*blockers)
    await execute(proposal, "Mahmoud", db)
    result = proposal.execution_result
    assert "error" not in result, result["error"]
    return proposal, result, tg, wx, len(lookups)


async def test_telegram_only_deployment_reaches_linked_owner_in_one_plain_dm(monkeypatch):
    proposal, result, tg, wx, lookups = await _run(monkeypatch, [_blocker(), _blocker(item="PAY-43")])
    assert result["sent"] == [SARAH] and result["failed"] == [] and result["skipped"] == []
    assert proposal.state == "executed" and lookups == 1
    (chat_id, text), = tg
    assert chat_id == "42"
    assert "PAY-42: https://dev.azure.com/northwind/PAY-42" in text
    assert "PAY-43: https://dev.azure.com/northwind/PAY-43" in text
    assert "**" not in text and "](" not in text
    assert wx == []  # Webex is not even constructed on a Telegram-only box


async def test_linked_owner_gets_telegram_even_when_webex_is_configured(monkeypatch):
    _, result, tg, wx, _ = await _run(monkeypatch, [_blocker()], webex_token="x", live=True)
    assert result["sent"] == [SARAH] and len(tg) == 1 and wx == []


async def test_unlinked_owner_falls_back_to_webex_markdown(monkeypatch):
    _, result, tg, wx, _ = await _run(monkeypatch, [_blocker()], linked=(),
                                      webex_token="x", live=True)
    assert result["sent"] == [SARAH] and tg == []
    (email, text), = wx
    assert email == SARAH and "**[PAY-42](https://dev.azure.com/northwind/PAY-42)**" in text


async def test_no_transport_configured_names_both_env_vars(monkeypatch):
    proposal, result, tg, wx, lookups = await _run(monkeypatch, [_blocker()],
                                                   telegram_token="", webex_token="")
    assert result["sent"] == [] and "TELEGRAM_BOT_TOKEN" in result["note"] \
        and "WEBEX_BOT_TOKEN" in result["note"]
    assert proposal.state == "approved" and not tg and not wx and lookups == 0


async def test_one_failed_telegram_dm_does_not_stop_the_others(monkeypatch):
    _, result, tg, _, _ = await _run(
        monkeypatch, [_blocker(), _blocker("Tom Okafor", TOM, "PAY-43")],
        linked=((SARAH, "42"), (TOM, "7")), telegram_fails=("7",),
    )
    assert result["sent"] == [SARAH] and result["failed"] == [f"{TOM}: boom"]
    assert [chat for chat, _ in tg] == ["42"]


async def test_without_a_session_nobody_is_looked_up_and_webex_behaves_as_before(monkeypatch):
    # No db → no chat-id lookup, so a linked owner still falls back to Webex; the
    # Webex-only path is byte-for-byte what it was before Telegram existed.
    _, result, tg, wx, _ = await _run(monkeypatch, [_blocker()], no_db=True,
                                      webex_token="x", live=True)
    assert result["sent"] == [SARAH] and tg == [] and len(wx) == 1
    _, result, tg, wx, _ = await _run(monkeypatch, [_blocker()], no_db=True)
    assert result["sent"] == [] and not tg and not wx
    assert result["skipped"] == ["Sarah Chen: no Telegram link and no Webex email on record"]
