"""Pure tests for standup-by-transcript (issue #105).

No network, no DB: ``groq_json`` is replaced by a canned extraction, the
session is a fake with queued query results, Redis is a dict, and the
Telegram client records DMs instead of sending them.
"""

import json
import uuid

import httpx

from app.config import settings
from app.integrations import standup_state
from app.models.standup import StandupEntry, StandupRound
from app.models.team import TeamMember
from app.services import standup_service
from app.services.standup_service import CONFIRM_STEP, QUESTIONS, StandupService


class _Scalars(list):
    def all(self):
        return list(self)


class FakeResult:
    def __init__(self, scalar=None, scalars=(), rows=()):
        self._scalar = scalar
        self._scalars = _Scalars(scalars)
        self._rows = list(rows)

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self._scalars

    def all(self):
        return self._rows


class FakeSession:
    """``get`` answers from a {(model, id): obj} map; ``execute`` pops queued results."""

    def __init__(self, results=(), objects=None):
        self._results = list(results)
        self._objects = objects or {}
        self.commits = 0

    async def get(self, model, pk):
        return self._objects.get((model, str(pk)))

    async def execute(self, stmt):
        assert self._results, f"unexpected extra query: {stmt}"
        return self._results.pop(0)

    async def commit(self):
        self.commits += 1


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        self.data.pop(key, None)

    async def aclose(self):
        pass


def _member(name, chat_id=None):
    return TeamMember(
        id=str(uuid.uuid4()),
        name=name,
        email=f"{name.split()[0].lower()}@northwind.dev",
        telegram_chat_id=chat_id,
    )


def _entry(round_id, member, **raw):
    return StandupEntry(
        id=str(uuid.uuid4()),
        round_id=round_id,
        member_id=member.id,
        raw_text={"messages": [], **raw},
    )


_EXTRACTED = {
    "speakers": [
        {
            "speaker": "Sarah Chen",
            "member": "Sarah Chen",
            "yesterday": "Closed the Loyalty DAL review",
            "today": "Pairing with Jonah on sandbox setup",
            "blocked": False,
            "blocker_text": "ignored when blocked is false",
        },
        {
            "speaker": "Jonah",
            "member": "Jonah Klein",  # first-name fallback in the code path too
            "yesterday": "Order-status endpoint wiring",
            "today": "Running integration tests",
            "blocked": True,
            "blocker_text": "Sandbox credentials not issued",
        },
        {"speaker": "Dave (contractor)", "member": None, "yesterday": "x", "today": "y"},
    ]
}


async def _ingest(monkeypatch, *, round_status="collecting", members, entries):
    round_ = StandupRound(id=str(uuid.uuid4()), status=round_status)
    for e in entries:
        e.round_id = round_.id
    session = FakeSession(
        [FakeResult(scalars=entries), FakeResult(scalars=members)],
        {(StandupRound, round_.id): round_},
    )
    redis, sent = FakeRedis(), []
    llm_calls = []

    async def fake_groq_json(prompt, system_prompt, **kw):
        llm_calls.append(prompt)
        return _EXTRACTED

    class FakeTelegram:
        def __init__(self, token):
            pass

        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    monkeypatch.setattr(settings, "telegram_bot_token", "t")
    monkeypatch.setattr(standup_service, "groq_json", fake_groq_json)
    monkeypatch.setattr(standup_service, "TelegramClient", FakeTelegram)
    monkeypatch.setattr(standup_state, "get_redis", lambda: redis)
    result = await StandupService(session).ingest_transcript(round_.id, "call notes...")
    return result, round_, sent, redis, llm_calls


async def test_ingest_maps_speakers_and_drafts_only_linked_members(monkeypatch):
    sarah, jonah = _member("Sarah Chen", "42"), _member("Jonah Klein")
    entries = [_entry(None, sarah), _entry(None, jonah)]
    result, round_, sent, redis, llm_calls = await _ingest(
        monkeypatch, members=[sarah, jonah], entries=entries
    )
    assert result == {
        "drafted": ["Sarah Chen"],
        "unresolved": ["Dave (contractor)"],
        "skipped": ["Jonah Klein: no Telegram link"],
    }
    assert len(llm_calls) == 1 and "Sarah Chen" in llm_calls[0]  # roster in the prompt
    # Draft lives in raw_text only: the answer columns stay empty until ✅.
    draft_entry, skipped_entry = entries[0], entries[1]
    assert draft_entry.yesterday is None and not draft_entry.completed
    assert draft_entry.raw_text["draft"] == {
        "yesterday": "Closed the Loyalty DAL review",
        "today": "Pairing with Jonah on sandbox setup",
        "blockers": None,  # blocked=false wins over stray blocker_text
    }
    assert skipped_entry.raw_text == {"messages": []}
    # One DM + one confirm conversation, keyed by the Telegram chat id.
    assert [c for c, _ in sent] == ["42"]
    assert "Closed the Loyalty DAL review" in sent[0][1] and "✅" in sent[0][1]
    convo = json.loads(redis.data["standup:convo:42"])
    assert convo["step"] == CONFIRM_STEP and convo["entry_id"] == draft_entry.id
    assert convo["round_id"] == round_.id


async def test_ingest_skips_members_who_already_answered(monkeypatch):
    sarah = _member("Sarah Chen")
    done = _entry(None, sarah)
    done.completed, done.yesterday = True, "Already said it"
    result, _, sent, redis, _ = await _ingest(monkeypatch, members=[sarah], entries=[done])
    assert result["drafted"] == [] and result["skipped"] == ["Sarah Chen: already answered or marked out"]
    assert done.yesterday == "Already said it" and "draft" not in done.raw_text
    assert not sent and not redis.data


async def test_ingest_makes_no_llm_call_when_round_is_closed(monkeypatch):
    sarah = _member("Sarah Chen")
    entry = _entry(None, sarah)
    try:
        await _ingest(monkeypatch, round_status="analyzed", members=[sarah], entries=[entry])
    except ValueError as exc:
        assert "already closed" in str(exc)
    else:
        raise AssertionError("closed round must raise")
    assert entry.raw_text == {"messages": []}


async def test_ingest_clears_convo_when_the_dm_fails(monkeypatch):
    sarah = _member("Sarah Chen", "42")
    entry = _entry(None, sarah)
    round_ = StandupRound(id=str(uuid.uuid4()), status="collecting")
    session = FakeSession(
        [FakeResult(scalars=[entry]), FakeResult(scalars=[sarah])],
        {(StandupRound, round_.id): round_},
    )
    redis = FakeRedis()

    class BrokenTelegram:
        def __init__(self, token):
            pass

        async def send_message(self, chat_id, text):
            raise httpx.ConnectError("telegram down")

    async def fake_groq_json(*a, **kw):
        return _EXTRACTED

    monkeypatch.setattr(settings, "telegram_bot_token", "t")
    monkeypatch.setattr(standup_service, "groq_json", fake_groq_json)
    monkeypatch.setattr(standup_service, "TelegramClient", BrokenTelegram)
    monkeypatch.setattr(standup_state, "get_redis", lambda: redis)
    result = await StandupService(session).ingest_transcript(round_.id, "notes")
    # Jonah isn't on this one-person roster -> unresolved, never drafted.
    assert result["unresolved"] == ["Jonah", "Dave (contractor)"]
    assert result["skipped"] == ["Sarah Chen: Telegram delivery failed"]
    assert not redis.data  # no dangling confirm conversation
    assert session.commits == 1 and entry.yesterday is None


# ------------------------------------------------------------ confirm / edit

async def _reply(monkeypatch, text, *, round_status="collecting", entry=None):
    sarah = _member("Sarah Chen")
    entry = entry or _entry(None, sarah, source="transcript", draft={
        "yesterday": "Closed the Loyalty DAL review",
        "today": "Pairing with Jonah",
        "blockers": "Waiting on a code review",
    })
    round_ = StandupRound(id=entry.round_id or str(uuid.uuid4()), status=round_status)
    entry.round_id = round_.id
    session = FakeSession(
        [FakeResult(rows=[(False,)])],  # _is_round_complete: someone else still pending
        {(StandupEntry, entry.id): entry, (StandupRound, round_.id): round_},
    )
    redis = FakeRedis()
    redis.data["standup:convo:42"] = json.dumps(
        {"round_id": round_.id, "entry_id": entry.id, "step": CONFIRM_STEP}
    )
    monkeypatch.setattr(standup_state, "get_redis", lambda: redis)
    result = await StandupService(session).record_answer("42", text)
    return result, entry, redis


async def test_checkmark_records_the_draft_as_the_answer(monkeypatch):
    result, entry, redis = await _reply(monkeypatch, "✅")
    assert result.entry_completed and not result.round_complete
    assert entry.completed and entry.yesterday == "Closed the Loyalty DAL review"
    assert entry.blockers == "Waiting on a code review"
    assert entry.raw_text["source"] == "transcript" and "draft" not in entry.raw_text
    assert not redis.data  # conversation closed


async def test_unconfirmed_draft_never_reaches_the_digest(monkeypatch):
    for text in ("✅ ", "ok", "sure"):
        result, entry, _ = await _reply(monkeypatch, text)
        if text == "✅ ":
            assert result.entry_completed  # surrounding whitespace is fine
            continue
        assert "Reply ✅" in (result.reply or "") and not result.entry_completed
        assert not entry.completed and entry.yesterday is None and entry.blockers is None


async def test_checkmark_after_the_round_closed_records_nothing(monkeypatch):
    result, entry, redis = await _reply(monkeypatch, "✅", round_status="analyzed")
    assert "already closed" in (result.reply or "") and not entry.completed
    assert entry.yesterday is None and not redis.data


async def test_pencil_restarts_the_three_questions(monkeypatch):
    for pencil in ("✏️", "✏"):  # with and without the variation selector
        result, entry, redis = await _reply(monkeypatch, pencil)
        assert result.reply == QUESTIONS["yesterday"] and not entry.completed
        assert '"step": "yesterday"' in redis.data["standup:convo:42"]
