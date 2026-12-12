"""Pure tests for the standup DM tasks + round arming (issues #26, #106).

No network, no DB: ``create_task_session`` is patched to a fake session whose
queries return canned results in order, ``members_to_prompt`` is stubbed at
class level, Redis is a dict, and both delivery paths (Telegram client / Webex
helper) are recorded, never sent.
"""

import uuid

from app.config import settings
from app.integrations import standup_state
from app.models.standup import StandupEntry, StandupRound
from app.models.team import TeamMember
from app.services.standup_service import StandupService
from app.tasks import standup_tasks


class FakeResult:
    def __init__(self, scalar=None, scalars=()):
        self._scalar = scalar
        self._scalars = list(scalars)

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self  # get_entries reads result.scalars().all()

    def all(self):
        return self._scalars


class FakeSession:
    def __init__(self, results):
        self._results = list(results)

    async def execute(self, stmt):
        assert self._results, f"unexpected extra query: {stmt}"
        return self._results.pop(0)

    def add(self, obj):  # start_round: the ORM objects are never flushed here
        pass

    async def flush(self):
        pass

    async def commit(self):
        pass


class FakeRedis:
    """Just enough async Redis (str values) for ``set_convo``/``get_convo``."""

    def __init__(self):
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def get(self, key):
        return self.data.get(key)

    async def aclose(self):
        pass


def _fake_ctx(results):
    session = FakeSession(results)

    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    return _Ctx()


def _async(value):
    async def _wrapper():
        return value

    return _wrapper()


def _member(name, chat_id=None):
    return TeamMember(id=str(uuid.uuid4()), name=name,
                      email=f"{name.split()[0].lower()}@northwind.dev",
                      telegram_chat_id=chat_id)


def _round():
    return StandupRound(id=str(uuid.uuid4()), status="collecting")


class RecordingTelegram:
    """Stands in for ``TelegramClient``; records (chat_id, text) instead of sending."""

    sent: list[tuple[str, str]] = []

    def __init__(self, token):
        pass

    async def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))


async def _run_nudge(monkeypatch, *, round_, members, entries):
    monkeypatch.setattr(standup_tasks, "create_task_session", lambda: _fake_ctx(
        [FakeResult(scalar=round_), FakeResult(scalars=entries)]
    ))
    if round_ is not None:
        monkeypatch.setattr(
            StandupService, "members_to_prompt", lambda self: _async(members)
        )
    RecordingTelegram.sent = []
    wx_sent = []

    async def fake_webex(member, text):
        wx_sent.append((member.email, text))
        return {"sent": True}

    monkeypatch.setattr(standup_tasks, "TelegramClient", RecordingTelegram)
    monkeypatch.setattr(standup_tasks, "_deliver_to_member_webex", fake_webex)
    return await standup_tasks._nudge(), RecordingTelegram.sent, wx_sent


def _entries(*members):
    """Rows the way ``start_round`` pre-creates them: one per prompted member,
    nobody answered yet (#129: having an entry is not having answered)."""
    return [
        StandupEntry(member_id=m.id, completed=False, raw_text={"messages": []})
        for m in members
    ]


def _out(entry):
    """What ``mark_member_skipped`` leaves behind: ``completed`` stays False."""
    entry.raw_text = {"messages": [], "skipped": True, "reason": "pto"}
    return entry


async def test_nudge_reaches_members_who_only_have_the_pre_created_entry(monkeypatch):
    # #129: start_round creates an entry per member before anyone answers, so
    # "has an entry" counted everyone as answered and nobody was ever nudged.
    round_ = _round()
    members = [_member("Sarah Chen"), _member("Tom Okafor")]
    result, tg_sent, wx_sent = await _run_nudge(
        monkeypatch, round_=round_, members=members, entries=_entries(*members),
    )
    assert result == {"round_id": round_.id, "nudged": 2, "skipped": []}
    assert [email for email, _ in wx_sent] == [m.email for m in members]
    assert not tg_sent


async def test_nudge_dmss_only_members_still_owing(monkeypatch):
    round_ = _round()
    answered, out, silent = (
        _member("Sarah Chen"), _member("Tom Okafor"), _member("Jonah Klein"),
    )
    entries = _entries(answered, out, silent)
    entries[0].completed = True  # record_answer on the last step
    _out(entries[1])  # /skip
    result, tg_sent, wx_sent = await _run_nudge(
        monkeypatch, round_=round_, members=[answered, out, silent], entries=entries,
    )
    assert result == {"round_id": round_.id, "nudged": 1, "skipped": []}
    assert [email for email, _ in wx_sent] == [silent.email]  # webex fallback
    assert not tg_sent


async def test_nudge_skips_when_everyone_answered_or_is_out(monkeypatch):
    answered, out = _member("Sarah Chen"), _member("Tom Okafor")
    entries = _entries(answered, out)
    entries[0].completed = True
    _out(entries[1])
    result, tg_sent, wx_sent = await _run_nudge(
        monkeypatch, round_=_round(), members=[answered, out], entries=entries,
    )
    assert result == {"skipped": "all_answered"}
    assert not tg_sent and not wx_sent


async def test_nudge_skips_without_collecting_round(monkeypatch):
    # No round result queued past the first query: if members_to_prompt were
    # called the fake session would assert on the extra query.
    result, tg_sent, wx_sent = await _run_nudge(
        monkeypatch, round_=None, members=[], entries=[],
    )
    assert result == {"skipped": "no_open_round"}
    assert not tg_sent and not wx_sent


async def test_nudge_prefers_telegram_for_linked_chats(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "t")
    monkeypatch.setattr(settings, "app_public_url", "http://lan:3002/")
    linked, webex_only = _member("Sarah Chen", chat_id="42"), _member("Tom Okafor")
    round_ = _round()
    result, tg_sent, wx_sent = await _run_nudge(
        monkeypatch, round_=round_, members=[linked, webex_only],
        entries=_entries(linked, webex_only),
    )
    assert result["nudged"] == 2
    assert [c for c, _ in tg_sent] == ["42"]
    assert "closes in ~15 minutes" in tg_sent[0][1]
    assert f"/?standup={round_.id}&member={linked.id}" in tg_sent[0][1]
    assert "](" not in tg_sent[0][1]  # #109: no raw Webex markdown on Telegram
    assert "Post your update here: " in tg_sent[0][1]
    assert len(wx_sent) == 1  # unlinked member falls back to webex


async def test_send_question_still_routes_through_webex_helper(monkeypatch):
    member = _member("Sarah Chen")
    sent = []

    async def fake_webex(m, text):
        sent.append((m.email, text))
        return {"sent": True}

    monkeypatch.setattr(settings, "app_public_url", "http://lan:3002/")
    monkeypatch.setattr(standup_tasks, "create_task_session", lambda: _fake_ctx(
        [FakeResult(scalar=member)]
    ))
    monkeypatch.setattr(standup_tasks, "_deliver_to_member_webex", fake_webex)
    result = await standup_tasks._send_question("r1", member.id)
    assert result == {"round_id": "r1", "member_id": member.id, "sent": True}
    assert sent and sent[0][0] == member.email
    # Webex speaks Markdown — the link syntax must survive (#109)
    assert "[Post your update here](" in sent[0][1]


async def test_send_question_prefers_telegram_for_linked_chats(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "t")
    monkeypatch.setattr(settings, "app_public_url", "http://lan:3002/")
    RecordingTelegram.sent = []
    wx_sent = []

    async def fake_webex(member, text):
        wx_sent.append(member.email)
        return {"sent": True}

    linked = _member("Sarah Chen", chat_id="42")
    monkeypatch.setattr(standup_tasks, "create_task_session", lambda: _fake_ctx(
        [FakeResult(scalar=linked)]
    ))
    monkeypatch.setattr(standup_tasks, "TelegramClient", RecordingTelegram)
    monkeypatch.setattr(standup_tasks, "_deliver_to_member_webex", fake_webex)
    result = await standup_tasks._send_question("r1", linked.id)
    assert result["sent"] is True
    assert [c for c, _ in RecordingTelegram.sent] == ["42"]  # the first question too
    text = RecordingTelegram.sent[0][1]
    assert "](" not in text and "Post your update here: " in text  # #109
    assert f"/?standup=r1&member={linked.id}" in text
    assert not wx_sent


# --- start_round arms the reply convo under the key record_answer looks up ---

async def _start_round(monkeypatch, members):
    redis = FakeRedis()
    monkeypatch.setattr(standup_state, "get_redis", lambda: redis)
    monkeypatch.setattr(StandupService, "members_to_prompt", lambda self: _async(members))
    await StandupService(FakeSession([])).start_round()
    return redis


async def test_start_round_arms_linked_members_under_telegram_chat_id(monkeypatch):
    """#106: the Telegram bot calls ``record_answer(chat_id, …)`` — the convo must
    live under that same chat_id, exactly where ``_send_question`` DMs."""
    monkeypatch.setattr(settings, "telegram_bot_token", "t")
    linked, webex_only = _member("Sarah Chen", chat_id="42"), _member("Tom Okafor")
    redis = await _start_round(monkeypatch, [linked, webex_only])
    assert await standup_state.get_convo(redis, "42") is not None
    assert await standup_state.get_convo(redis, linked.email) is None
    assert await standup_state.get_convo(redis, webex_only.email) is not None


async def test_start_round_falls_back_to_email_without_telegram(monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", "")
    linked = _member("Sarah Chen", chat_id="42")
    redis = await _start_round(monkeypatch, [linked])
    assert await standup_state.get_convo(redis, linked.email) is not None
    assert await standup_state.get_convo(redis, "42") is None
