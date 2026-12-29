"""Pure tests for the Telegram bot command routing (issue #18).

No network, no DB: ``create_task_session`` is patched to an opaque session,
and the two DB touches (``member_for_chat`` / ``BriefService.latest``) are
stubbed at class level. Rendering runs for real on an in-memory Brief.
"""

from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.api.v1.exec import DecisionItem
from app.config import settings
from app.integrations import commands, standup_state, telegram_bot
from app.integrations.telegram_bot import handle_update
from app.models.agent_run import AgentRun
from app.models.brief import Brief
from app.models.confidence import ConfidenceSnapshot
from app.models.llm_call import LLMCall
from app.models.proposal import Proposal
from app.models.sprint import Sprint
from app.models.standup import StandupEntry, StandupRound
from app.schemas.dashboard import AgingItem, FlowBucket, FlowMetrics, StageWait, TeamLoadRow
from app.services.agent_analysis_service import AgentAnalysisService
from app.services.ask_service import AskService
from app.services.brief_service import BriefService
from app.services.proposal_executor import apply_decision
from app.services.sprint_report_service import render_sprint_report
from app.services.sprint_service import SprintNotFoundError
from app.services.standup_service import AnswerResult, StandupService
from app.services.team_service import TeamService
from app.models.team import TeamMember
from app.models.task import Task


class FakeClient:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return {}


class _FakeSessionCtx:
    def __init__(self, session=None):
        self.session = object() if session is None else session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


class FakeRedis:
    """Just enough async Redis (str values) for the ask-history path."""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttl: int | None = None

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value
        self.ttl = ex

    async def delete(self, key):
        self.data.pop(key, None)

    async def aclose(self):
        pass


def _member() -> TeamMember:
    return TeamMember(name="Sarah Chen", email="sarah@northwind.dev")


def _brief() -> Brief:
    return Brief(
        brief_date=date(2026, 11, 16),
        headline="Sprint 2404 on track",
        content={"shipped": ["Payment retry job"], "numbers": {"confidence": "82%"}},
    )


async def _run(monkeypatch, text, *, member=True, brief=True, session=None):
    monkeypatch.setattr(
        telegram_bot, "create_task_session", lambda: _FakeSessionCtx(session)
    )
    monkeypatch.setattr(
        StandupService, "member_for_chat", lambda self, chat_id: _async(_member() if member else None)
    )
    monkeypatch.setattr(
        BriefService, "latest", lambda self: _async(_brief() if brief else None)
    )
    recorded = []

    async def _record(self, chat_id, text):
        recorded.append(text)
        return AnswerResult(reply=None)

    monkeypatch.setattr(StandupService, "record_answer", _record)

    client = FakeClient()
    await handle_update(
        {"message": {"chat": {"id": 42}, "text": text, "from": {"username": "sarah"}}},
        client,
    )
    return client, recorded


def _async(value):
    async def _wrapper():
        return value

    return _wrapper()


def _snap(value: float, direction: str = "steady") -> ConfidenceSnapshot:
    return ConfidenceSnapshot(
        sprint_id="s1",
        snapshot_date=date(2026, 11, 16),
        confidence_value=value,
        factors={"direction": direction},
    )


async def _run_confidence(monkeypatch, text, *, member=True, fetch=lambda session: (72.0, [])):
    async def _fetch(session):
        return fetch(session)

    monkeypatch.setattr(commands, "_fetch_confidence", _fetch)
    return await _run(monkeypatch, text, member=member)


def _blockers_data(**over):
    base = {
        "sprint": "Sprint 2404",
        "asOf": "2026-11-18T09:00:00+00:00",
        "staleThresholdDays": 3,
        "summary": {"totalBlockers": 2, "critical": 1, "medium": 1, "low": 0},
        "blockers": [
            {
                "severity": "High",
                "item": "DEV-101",
                "title": "Fix checkout timeout",
                "type": "On Hold",
                "daysBlocked": 4,
                "member": "Sarah Chen",
            },
            {
                "severity": "Medium",
                "item": "DEV-102",
                "title": "Migrate icons",
                "type": "Waiting",
                "daysBlocked": 5,
                "member": "Unassigned",
            },
        ],
        "overloaded": [],
    }
    base.update(over)
    return base


async def _run_blockers(monkeypatch, *, member=True, data=None):
    """Stub the pure extraction; fail hard if /blockers ever routes to the LLM/persisting path."""
    async def _data(self):
        return _blockers_data() if data is None else data

    def _forbidden(self):
        raise AssertionError("/blockers must stay deterministic: no detect_blockers/_save")

    monkeypatch.setattr(AgentAnalysisService, "detect_blockers_data", _data)
    monkeypatch.setattr(AgentAnalysisService, "detect_blockers", _forbidden)
    monkeypatch.setattr(AgentAnalysisService, "_save", _forbidden)
    return await _run(monkeypatch, "/blockers", member=member)


async def _run_ask(
    monkeypatch, *texts, member=True, answer: str | Exception | list[str | Exception] = "Two items slipped",
    redis: FakeRedis | None = None,
):
    """Patch AskService.answer at class level; returns (replies, questions, histories).

    ``answer`` is one value reused for every call, or a list zipped with ``texts``.
    """
    redis = redis or FakeRedis()  # fresh memory per test
    monkeypatch.setattr(standup_state, "get_redis", lambda: redis)
    asked: list[str] = []
    histories: list[list | None] = []
    answers = answer if isinstance(answer, list) else [answer] * len(texts)

    async def _answer(self, question, history=None):
        asked.append(question)
        histories.append(history)
        result = answers[len(asked) - 1]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(AskService, "answer", _answer)
    sent: list[tuple[str, str]] = []
    for text in texts:
        client, _ = await _run(monkeypatch, text, member=member)
        sent.extend(client.sent)
    return sent, asked, histories


async def test_confidence_with_data(monkeypatch):
    sprint_a = Sprint(name="Sprint 2404", start_date=date(2026, 11, 2), end_date=date(2026, 11, 13))
    sprint_b = Sprint(name="Sprint 2405", start_date=date(2026, 11, 9), end_date=date(2026, 11, 20))
    client, _ = await _run_confidence(
        monkeypatch,
        "/confidence",
        fetch=lambda session: (
            72.0,
            [(sprint_a, _snap(78.0, "improving")), (sprint_b, _snap(55.0, "declining"))],
        ),
    )
    (chat_id, reply), = client.sent
    assert "72" in reply
    assert "Sprint 2404" in reply and "Sprint 2405" in reply
    assert "On track" in reply and "↑" in reply and "↓" in reply
    assert len(reply) < 4096


async def test_confidence_no_data(monkeypatch):
    client, _ = await _run_confidence(
        monkeypatch, "/confidence", fetch=lambda session: (None, [])
    )
    assert "No confidence data yet" in client.sent[0][1]


async def test_confidence_unlinked_chat(monkeypatch):
    client, _ = await _run_confidence(monkeypatch, "/confidence", member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_status_with_brief(monkeypatch):
    client, recorded = await _run(monkeypatch, "/status")
    assert not recorded
    (chat_id, reply), = client.sent
    assert chat_id == "42"
    assert "Sprint 2404 on track" in reply
    assert "Payment retry job" in reply
    assert "Briefs page" in reply
    assert len(reply) < 4096  # Telegram hard limit


async def test_status_without_brief(monkeypatch):
    client, _ = await _run(monkeypatch, "/status", brief=False)
    assert "No brief yet" in client.sent[0][1]


async def test_status_unlinked_chat(monkeypatch):
    client, _ = await _run(monkeypatch, "/status", member=False)
    assert "/start <code>" in client.sent[0][1]


def test_status_default_renderer_stays_telegram():
    """Slack passes its own renderer (#125): the default must not drift to it."""
    assert commands.run_command.__kwdefaults__ == {"brief_text": BriefService.to_telegram_text}


async def test_ask_answers_question(monkeypatch):
    sent, asked, histories = await _run_ask(monkeypatch, "/ask what slipped this sprint?")
    assert asked == ["what slipped this sprint?"]
    assert histories == [None]  # first turn has no memory
    assert sent[0][1] == "Two items slipped"


async def test_ask_followup_receives_previous_turn(monkeypatch):
    sent, asked, histories = await _run_ask(
        monkeypatch, "/ask what slipped?", "/ask what about last sprint?"
    )
    assert len(asked) == 2
    assert histories[1] == [
        {"role": "user", "content": "what slipped?"},
        {"role": "assistant", "content": "Two items slipped"},
    ]


async def test_ask_llm_failure_leaves_history_empty(monkeypatch):
    sent, asked, histories = await _run_ask(
        monkeypatch, "/ask mood?", "/ask anything else?", answer=[RuntimeError("boom"), "ok"]
    )
    assert "Couldn't answer that" in sent[0][1]
    assert sent[1][1] == "ok"
    assert histories[1] is None  # failed turn appended nothing


async def test_ask_history_capped_at_six_messages(monkeypatch):
    _, _, histories = await _run_ask(
        monkeypatch, *[f"/ask q{i}" for i in range(9)], answer="a"
    )
    assert histories[8] == [
        {"role": "user", "content": "q5"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "q6"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "q7"},
        {"role": "assistant", "content": "a"},
    ]


async def test_ask_bare_command_usage_hint(monkeypatch):
    sent, asked, _ = await _run_ask(monkeypatch, "/ask")
    assert not asked
    assert "Usage: /ask" in sent[0][1]


async def test_ask_llm_failure_graceful(monkeypatch):
    sent, asked, _ = await _run_ask(
        monkeypatch, "/ask what's the mood?", answer=RuntimeError("boom")
    )
    assert asked == ["what's the mood?"]
    assert "Couldn't answer that" in sent[0][1]


async def test_ask_persists_history_to_redis(monkeypatch):
    r = FakeRedis()
    await _run_ask(monkeypatch, "/ask what slipped?", redis=r)
    assert json.loads(r.data["telegram:ask:42"]) == [
        {"role": "user", "content": "what slipped?"},
        {"role": "assistant", "content": "Two items slipped"},
    ]
    assert r.ttl == 86400


async def test_ask_helpers_round_trip_with_cap():
    r = FakeRedis()
    turns = [{"role": "user", "content": f"q{i}"} for i in range(8)]
    await standup_state.set_ask_history(r, "42", turns)
    assert await standup_state.get_ask_history(r, "42") == turns[-6:]
    await standup_state.delete_ask_history(r, "42")
    assert await standup_state.get_ask_history(r, "42") is None


async def test_reset_clears_ask_history(monkeypatch):
    sent, asked, histories = await _run_ask(
        monkeypatch, "/ask what slipped?", "/reset", "/ask anything else?"
    )
    assert "Fresh start" in sent[1][1]
    assert histories == [None, None]  # post-reset turn starts from scratch


async def test_reset_unlinked_chat(monkeypatch):
    client, _ = await _run(monkeypatch, "/reset", member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_ask_unlinked_chat(monkeypatch):
    sent, asked, _ = await _run_ask(monkeypatch, "/ask anything", member=False)
    assert not asked
    assert "/start <code>" in sent[0][1]


async def test_blockers_lists_stuck_items(monkeypatch):
    client, _ = await _run_blockers(monkeypatch)
    reply = client.sent[0][1]
    assert "🚧 2 stuck item(s) — 1 high, 1 medium, 0 low (Sprint 2404)" in reply
    assert "[High] DEV-101 — Fix checkout timeout · On Hold, 4d (Sarah Chen)" in reply
    assert "[Medium] DEV-102 — Migrate icons · Waiting, 5d (Unassigned)" in reply


async def test_blockers_caps_at_ten_lines_and_4000_chars(monkeypatch):
    def items(title_len):
        return [
            {"severity": "High", "item": f"DEV-{i}", "title": "T" * title_len,
             "type": "On Hold", "daysBlocked": 9, "member": "Sarah Chen"}
            for i in range(40)
        ]

    counts = {"totalBlockers": 40, "critical": 40, "medium": 0, "low": 0}
    # Short titles: the [:10] slice shows the first ten items only.
    client, _ = await _run_blockers(
        monkeypatch, data=_blockers_data(summary=counts, blockers=items(40))
    )
    reply = client.sent[0][1]
    assert "DEV-9" in reply and "DEV-10" not in reply
    # Long titles: the reply itself stays under Telegram's cap.
    client, _ = await _run_blockers(
        monkeypatch, data=_blockers_data(summary=counts, blockers=items(480))
    )
    assert len(client.sent[0][1]) <= 4000


async def test_blockers_clean_board(monkeypatch):
    client, _ = await _run_blockers(
        monkeypatch,
        data=_blockers_data(
            summary={"totalBlockers": 0, "critical": 0, "medium": 0, "low": 0}, blockers=[]
        ),
    )
    assert "Nothing stuck right now" in client.sent[0][1]


async def test_blockers_unlinked_chat(monkeypatch):
    client, _ = await _run_blockers(monkeypatch, member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_help_lists_commands(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    reply = client.sent[0][1]
    assert "/start" in reply and "/status" in reply and "/blockers" in reply and "/reset" in reply and "standup" in reply
    assert "/skip" in reply


class _Rows:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _ScriptedSession:
    """Just enough async session for mark_skipped: ordered query results."""

    def __init__(self, results):
        self.results = list(results)
        self.added = []

    async def execute(self, query):
        return _Rows(self.results.pop(0))  # IndexError = one query too many

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        pass


def _open_round() -> StandupRound:
    return StandupRound(status="collecting", trigger="manual")


async def test_skip_creates_entry_with_reason():
    session = _ScriptedSession([_member(), _open_round(), None])
    reply = await StandupService(session).mark_skipped("42", "pto")
    assert "out for today's standup" in reply
    entry, = session.added
    assert entry.raw_text == {"skipped": True, "reason": "pto"}


async def test_skip_repeat_updates_existing_entry():
    existing = StandupEntry(round_id="r1", member_id="m1", raw_text={"messages": []})
    session = _ScriptedSession([_member(), _open_round(), existing])
    reply = await StandupService(session).mark_skipped("42", "")
    assert "out for today's standup" in reply
    assert not session.added  # repeat /skip updates the same row, no duplicate insert
    assert existing.raw_text == {"messages": [], "skipped": True, "reason": "out today"}


async def test_skip_without_open_round():
    session = _ScriptedSession([_member(), None])
    reply = await StandupService(session).mark_skipped("42", "pto")
    assert "No open standup round" in reply


async def test_skip_by_member_needs_no_chat_lookup():
    session = _ScriptedSession([_open_round(), None])  # two queries only: the round, then the entry
    reply = await StandupService(session).mark_member_skipped(_member(), "pto")
    assert "out for today's standup" in reply
    entry, = session.added
    assert entry.raw_text == {"skipped": True, "reason": "pto"}


async def test_skip_by_member_without_open_round():
    session = _ScriptedSession([None])
    reply = await StandupService(session).mark_member_skipped(_member(), "pto")
    assert "No open standup round" in reply


async def _run_skip(monkeypatch, text, *, member=True):
    calls = []

    async def _skip(self, chat_id, reason):
        calls.append((chat_id, reason))
        return "You're marked out for today's standup — no more nudges 🏖"

    monkeypatch.setattr(StandupService, "mark_skipped", _skip)
    client, _ = await _run(monkeypatch, text, member=member)
    return client, calls


async def test_skip_relays_reason(monkeypatch):
    client, calls = await _run_skip(monkeypatch, "/skip pto")
    assert calls == [("42", "pto")]
    assert "out for today's standup" in client.sent[0][1]


async def test_skip_bare_command(monkeypatch):
    _, calls = await _run_skip(monkeypatch, "/skip")
    assert calls == [("42", "")]


async def test_skip_unlinked_chat(monkeypatch):
    client, calls = await _run_skip(monkeypatch, "/skip pto", member=False)
    assert not calls
    assert "/start <code>" in client.sent[0][1]


OFF_LINE = "🗓️ Time off recorded: Thu 17 Dec — sick."


async def _run_off(monkeypatch, text, *, member=True):
    calls = []

    async def _off(self, member, args):
        calls.append((member, args))
        return OFF_LINE

    monkeypatch.setattr(TeamService, "record_time_off", _off)
    client, _ = await _run(monkeypatch, text, member=member)
    return client, calls


async def test_off_hands_the_member_and_the_rest_of_the_line_over(monkeypatch):
    client, calls = await _run_off(monkeypatch, "/off tomorrow sick")
    [(member, args)] = calls
    assert (member.name, member.email, args) == ("Sarah Chen", "sarah@northwind.dev", "tomorrow sick")
    assert client.sent == [("42", OFF_LINE)]


async def test_off_unlinked_chat(monkeypatch):
    client, calls = await _run_off(monkeypatch, "/off tomorrow sick", member=False)
    assert not calls
    assert "/start <code>" in client.sent[0][1]


async def test_unknown_command_not_recorded_as_answer(monkeypatch):
    client, recorded = await _run(monkeypatch, "/foo bar")
    assert not recorded
    assert "/help" in client.sent[0][1]


# ------------------------------------------------------------------
# /team (issue #33)
# ------------------------------------------------------------------


def _load_row(name, capacity, assigned, points=0) -> TeamLoadRow:
    return TeamLoadRow(
        id=name,
        name=name,
        role="Developer",
        capacity_hours=capacity,
        assigned_hours=assigned,
        open_points=points,
        in_progress=0,
        done=0,
        stale=0,
    )


_DEFAULT_TEAM = [
    _load_row("Sarah Chen", 40, 50, points=8),  # over
    _load_row("Alex Kim", 40, 34, points=5),  # 85%
    _load_row("Idle Person", 0, 0),  # skipped
    _load_row("Marta Diaz", 30, 21),  # 70%
]


async def _run_team(monkeypatch, *, member=True, rows=_DEFAULT_TEAM):
    async def _fetch(session):
        return rows

    monkeypatch.setattr(commands, "_fetch_team_load", _fetch)
    return await _run(monkeypatch, "/team", member=member)


async def test_team_renders_and_sorts(monkeypatch):
    client, recorded = await _run_team(monkeypatch)
    assert not recorded
    reply = client.sent[0][1]
    assert "👥 Team load — 1 over capacity" in reply
    assert "⚠️ Sarah Chen — 50/40h (125%) · 8 pts open" in reply
    assert "Alex Kim — 34/40h (85%) · 5 pts open" in reply
    assert "Idle Person" not in reply
    assert reply.index("Sarah Chen") < reply.index("Alex Kim") < reply.index("Marta Diaz")
    assert len(reply) < 4096


async def test_team_zero_capacity_counts_as_over(monkeypatch):
    client, _ = await _run_team(
        monkeypatch, rows=[_load_row("Sarah Chen", 0, 5, points=2)]
    )
    reply = client.sent[0][1]
    assert "1 over capacity" in reply
    assert "⚠️ Sarah Chen — 5/0h (n/a) · 2 pts open" in reply


async def test_team_row_cap(monkeypatch):
    rows = [_load_row(f"Member {i:02d}", 40, 40) for i in range(25)]
    client, _ = await _run_team(monkeypatch, rows=rows)
    reply = client.sent[0][1]
    assert "+5 more" in reply
    assert "Member 19" in reply
    assert "Member 20" not in reply  # 20 rows kept, numbered 00..19


async def test_team_char_cap(monkeypatch):
    rows = [_load_row("N" * 300, 40, 40) for _ in range(20)]
    client, _ = await _run_team(monkeypatch, rows=rows)
    assert len(client.sent[0][1]) <= 4000  # 20 rows x ~330 chars, hard-sliced


async def test_team_no_active_sprint(monkeypatch):
    client, _ = await _run_team(monkeypatch, rows=None)
    assert client.sent[0][1] == (
        "No active sprint — /team shows load for the current sprint."
    )


async def test_team_unlinked_chat(monkeypatch):
    client, _ = await _run_team(monkeypatch, member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_help_lists_team(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    assert "/team" in client.sent[0][1]


# ------------------------------------------------------------------
# /usage (issue #45)
# ------------------------------------------------------------------


class _ScalarRows:
    """execute() result stub: ``.scalars().all()`` like SQLAlchemy."""

    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return self.rows


class _UsageSession:
    def __init__(self, rows):
        self.rows = rows

    async def execute(self, query):
        return _ScalarRows(self.rows)


def _call(feature: str, total_tokens: int, latency_ms: int) -> LLMCall:
    return LLMCall(
        feature=feature,
        model="llama-3",
        prompt_tokens=total_tokens // 2,
        completion_tokens=total_tokens - total_tokens // 2,
        total_tokens=total_tokens,
        latency_ms=latency_ms,
        created_at=datetime.now(timezone.utc),
    )


async def _run_usage(monkeypatch, *, member=True, rows=None):
    session = _UsageSession(rows or [])
    return await _run(monkeypatch, "/usage", member=member, session=session)


async def test_usage_happy_path(monkeypatch):
    rows = [
        _call("brief", 8_200, 300),
        _call("ask", 3_100, 500),
        _call("ask", 60, 100),
    ]
    client, recorded = await _run_usage(monkeypatch, rows=rows)
    assert not recorded
    reply = client.sent[0][1]
    assert "LLM usage (7d): 3 calls · 11,360 tokens · avg 300ms" in reply
    assert "top: brief 8.2k · ask 3.2k" in reply
    assert len(reply) < 4096


async def test_usage_empty_ledger(monkeypatch):
    client, _ = await _run_usage(monkeypatch, rows=[])
    assert client.sent[0][1] == "No LLM calls logged in the last 7 days."


async def test_usage_unlinked_chat(monkeypatch):
    client, _ = await _run_usage(monkeypatch, member=False)
    assert "/start <code>" in client.sent[0][1]


def test_usage_token_formats_and_tiebreak():
    reply = commands._render_usage(
        {
            "calls": 3,
            "total_tokens": 1_500_999,
            "avg_latency_ms": 10,
            "by_feature": {
                "big": {"calls": 1, "total_tokens": 1_500_000},
                "beta": {"calls": 1, "total_tokens": 999},
                "alpha": {"calls": 1, "total_tokens": 999},
            },
        }
    )
    assert "top: big 1.5M · alpha 999 · beta 999" in reply


async def test_usage_with_budget_appends_today_line(monkeypatch):
    monkeypatch.setattr(settings, "llm_daily_token_budget", 10_000)
    rows = [_call("brief", 8_200, 300), _call("ask", 3_100, 500)]
    client, _ = await _run_usage(monkeypatch, rows=rows)
    assert "today: 11.3k/10.0k (113%)" in client.sent[0][1]


async def test_usage_zero_budget_keeps_reply_unchanged(monkeypatch):
    monkeypatch.setattr(settings, "llm_daily_token_budget", 0)
    rows = [_call("brief", 8_200, 300)]
    client, _ = await _run_usage(monkeypatch, rows=rows)
    assert "today:" not in client.sent[0][1]


async def test_help_lists_usage(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    assert "/usage" in client.sent[0][1]


# ------------------------------------------------------------------
# /forecast (issue #23)
# ------------------------------------------------------------------


def _active_sprint() -> Sprint:
    return Sprint(
        name="Sprint 2404",
        start_date=date(2026, 11, 2),
        end_date=date(2026, 11, 27),
    )


_FORECAST_PAYLOAD = {
    "p50_days": 7,
    "p85_days": 14,
    "on_time_probability": 0.62,
    "iterations": 1000,
    "unit": "points",
    "remaining": 18,
    "weekly_throughput": [10, 12, 8, 14, 9, 11],
}


async def _run_forecast(
    monkeypatch, payload, *, member=True, sprint: Sprint | None = _active_sprint(), gone=False
):
    async def _forecast(db, sprint_id):
        if gone:
            raise SprintNotFoundError(sprint_id)
        return payload

    monkeypatch.setattr(commands, "forecast", _forecast)
    session = _ScriptedSession([sprint])  # execute() wraps each result in _Rows
    return await _run(monkeypatch, "/forecast", member=member, session=session)


async def test_forecast_renders_percentiles_and_odds(monkeypatch):
    client, recorded = await _run_forecast(monkeypatch, _FORECAST_PAYLOAD)
    assert not recorded
    reply = client.sent[0][1]
    assert "Sprint 2404" in reply and "2026-11-27" in reply
    assert "p50 7d" in reply and "p85 14d" in reply and "62%" in reply
    assert "18 points left" in reply
    assert len(reply) < 4096


async def test_forecast_done(monkeypatch):
    client, _ = await _run_forecast(monkeypatch, {"done": True})
    assert "Sprint 2404 is already done." in client.sent[0][1]


async def test_forecast_insufficient_history(monkeypatch):
    client, _ = await _run_forecast(
        monkeypatch, {"sufficient_history": False, "weekly_throughput": [0, 3, 0, 0, 0, 0]}
    )
    assert "Not enough throughput history" in client.sent[0][1]


async def test_forecast_no_active_sprint(monkeypatch):
    client, _ = await _run_forecast(monkeypatch, _FORECAST_PAYLOAD, sprint=None)
    assert client.sent[0][1] == "No active sprint to forecast."


async def test_forecast_sprint_vanished(monkeypatch):
    client, _ = await _run_forecast(monkeypatch, _FORECAST_PAYLOAD, gone=True)
    assert client.sent[0][1] == "Sprint vanished."


async def test_forecast_unlinked_chat(monkeypatch):
    client, _ = await _run_forecast(monkeypatch, _FORECAST_PAYLOAD, member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_help_lists_forecast(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    assert "/forecast" in client.sent[0][1]


async def test_plain_text_still_records_answer(monkeypatch):
    client, recorded = await _run(monkeypatch, "Shipped the retry job")
    assert recorded == ["Shipped the retry job"]
    assert not client.sent  # AnswerResult(reply=None) -> nothing sent


# ------------------------------------------------------------------
# /groom (issue #51)
# ------------------------------------------------------------------


def _groom_data(**over):
    base = {
        "summary": {"stale": 2, "unestimated": 1, "unassigned": 3, "duplicates": 0, "unrefined": 0, "autopilot_skipped": 0},
        "items": [
            {"category": "stale", "ref": "DEV-201", "title": "Fix search ranking", "days": 21},
            {"category": "stale", "ref": "DEV-202", "title": "Migrate icons", "days": 18},
            {"category": "unestimated", "ref": "DEV-203", "title": "Storefront badges", "days": 4},
            {"category": "unassigned", "ref": "DEV-203", "title": "Storefront badges", "days": 4},
            {"category": "unassigned", "ref": "DEV-204", "title": "Rate-limit webhook", "days": 2},
            {"category": "unassigned", "ref": "DEV-205", "title": "Purge old exports", "days": 1},
        ],
    }
    base.update(over)
    return base


async def _run_groom(monkeypatch, *, member=True, data=None):
    """Stub the pure extraction; fail hard if /groom ever routes to a persisting path."""

    async def _data(self):
        return _groom_data() if data is None else data

    def _forbidden(self):
        raise AssertionError("/groom must stay deterministic: no _save")

    monkeypatch.setattr(AgentAnalysisService, "grooming_data", _data)
    monkeypatch.setattr(AgentAnalysisService, "_save", _forbidden)
    return await _run(monkeypatch, "/groom", member=member)


async def test_groom_renders_counts_and_items(monkeypatch):
    client, recorded = await _run_groom(monkeypatch)
    assert not recorded
    reply = client.sent[0][1]
    assert "2 stale" in reply and "1 unestimated" in reply and "3 unassigned" in reply
    assert "DEV-201 Fix search ranking" in reply and "21d" in reply
    assert "[unassigned] DEV-204" in reply
    assert "autopilot-skipped" not in reply  # a zero count stays off the header
    assert len(reply) < 4096


async def test_groom_clean_backlog(monkeypatch):
    data = _groom_data(summary={"stale": 0, "unestimated": 0, "unassigned": 0, "duplicates": 0, "unrefined": 0, "autopilot_skipped": 0}, items=[])
    client, _ = await _run_groom(monkeypatch, data=data)
    assert "clean" in client.sent[0][1]


async def test_groom_names_each_duplicate_and_what_it_copies(monkeypatch):
    data = _groom_data(
        summary={"stale": 0, "unestimated": 0, "unassigned": 0, "duplicates": 1, "unrefined": 0, "autopilot_skipped": 0},
        items=[{"category": "duplicate", "ref": "DEV-207", "title": "Purge old exports", "days": 3,
                "of": "DEV-205"}],
    )
    client, _ = await _run_groom(monkeypatch, data=data)
    reply = client.sent[0][1]
    assert "1 duplicate" in reply
    assert "[duplicate] DEV-207 Purge old exports · dup of DEV-205" in reply
    assert "3d" not in reply


async def test_groom_counts_unrefined_items(monkeypatch):
    data = _groom_data(
        summary={
            "stale": 0,
            "unestimated": 0,
            "unassigned": 0,
            "duplicates": 0,
            "unrefined": 2,
            "autopilot_skipped": 0,
        },
        items=[
            {"category": "unrefined", "ref": "DEV-209", "title": "Rate-limit webhook", "days": 3},
            {"category": "unrefined", "ref": "DEV-210", "title": "Export billing CSV", "days": 1},
        ],
    )
    client, _ = await _run_groom(monkeypatch, data=data)
    reply = client.sent[0][1]
    assert "2 unrefined" in reply
    assert "[unrefined] DEV-209 Rate-limit webhook · 3d" in reply


async def test_groom_counts_autopilot_passes(monkeypatch):
    data = _groom_data(
        summary={
            "stale": 0,
            "unestimated": 0,
            "unassigned": 0,
            "duplicates": 0,
            "unrefined": 0,
            "autopilot_skipped": 1,
        },
        items=[
            {"category": "autopilot_skipped", "ref": "DEV-211", "title": "Vectors", "days": 2},
        ],
    )
    client, _ = await _run_groom(monkeypatch, data=data)
    reply = client.sent[0][1]
    assert "1 autopilot-skipped" in reply
    assert "[autopilot_skipped] DEV-211 Vectors · 2d" in reply


async def test_groom_unlinked_chat(monkeypatch):
    client, _ = await _run_groom(monkeypatch, member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_help_lists_groom(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    assert "/groom" in client.sent[0][1]


# ------------------------------------------------------------------
# grooming_data service contract (issue #54)
# ------------------------------------------------------------------


class FakeResult:
    def __init__(self, scalar=None, rows=()):
        self._scalar = scalar
        self._rows = list(rows)

    def scalar(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class FakeSession:
    """Pops one canned result per execute(); a reintroduced Sprint query
    breaks this contract by desynchronizing the queue."""

    def __init__(self, results):
        self._results = list(results)

    async def execute(self, stmt):
        assert self._results, f"unexpected extra query: {stmt}"
        return self._results.pop(0)


async def test_grooming_data_is_backlog_wide_without_active_sprint():
    # No Sprint query is made at all: three results, three queries.
    rows = [
        Task(title="Fix loyalty rounding", status="todo", story_points=3,
             assignee_id="11111111-1111-1111-1111-111111111111", external_id="4130"),
        Task(title="Storefront badges", status="backlog", story_points=None,
             assignee_id="22222222-2222-2222-2222-222222222222", external_id="4131"),
        Task(title="Rate-limit webhook", status="todo", story_points=2,
             assignee_id=None, external_id="4132"),
    ]
    session = FakeSession(
        [FakeResult(scalar=None), FakeResult(), FakeResult(rows=rows)]
    )
    data = await AgentAnalysisService(session).grooming_data()
    assert data["summary"] == {"stale": 0, "unestimated": 1, "unassigned": 1, "duplicates": 0, "unrefined": 3, "autopilot_skipped": 0}
    assert any(
        i["category"] == "unestimated" and i["ref"] == "#4131" for i in data["items"]
    )


# ------------------------------------------------------------------
# /flow (issue #61)
# ------------------------------------------------------------------


def _flow_metrics(**over) -> FlowMetrics:
    base = FlowMetrics(
        days=30,
        history_starts=date(2026, 10, 29),
        throughput=[
            FlowBucket(date=date(2026, 11, 20), count=11),
            FlowBucket(date=date(2026, 11, 21), count=7),
        ],
        cycle_time_p50=3.2,
        cycle_time_p85=7.9,
        lead_time_p50=5.0,
        items=[],
        cfd=[],
        aging_wip=[
            AgingItem(
                task_id="1",
                title="Fix checkout timeout",
                status="in_progress",
                days_in_status=4.6,
                assignee_name="Sarah Chen",
            ),
            AgingItem(task_id="2", title="Migrate icons", status="review", days_in_status=2.3),
        ],
    )
    for key, value in over.items():
        setattr(base, key, value)
    return base


async def _run_flow(monkeypatch, metrics, *, member=True):
    async def _flow(self, days=30):
        return metrics

    monkeypatch.setattr(commands.DashboardService, "flow_metrics", _flow)
    return await _run(monkeypatch, "/flow", member=member)


async def test_flow_renders_header_and_aging(monkeypatch):
    client, recorded = await _run_flow(monkeypatch, _flow_metrics())
    assert not recorded
    reply = client.sent[0][1]
    assert "🌀 Flow (30d): cycle p50 3.2d · p85 7.9d · lead p50 5.0d · 18 done" in reply
    assert "⏳ Fix checkout timeout · 5d in in_progress · Sarah Chen" in reply
    assert "⏳ Migrate icons · 2d in review" in reply
    assert len(reply) < 4096


async def test_flow_missing_segment_never_prints_none(monkeypatch):
    client, _ = await _run_flow(monkeypatch, _flow_metrics(lead_time_p50=None))
    reply = client.sent[0][1]
    assert "lead" not in reply
    assert "None" not in reply
    assert "cycle p50 3.2d" in reply


async def test_flow_empty_metrics(monkeypatch):
    empty = FlowMetrics(days=30, throughput=[], items=[], cfd=[], aging_wip=[])
    client, _ = await _run_flow(monkeypatch, empty)
    assert client.sent[0][1] == (
        "Not enough transition history yet — /flow needs completed items."
    )


async def test_flow_unlinked_chat(monkeypatch):
    client, _ = await _run_flow(monkeypatch, _flow_metrics(), member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_flow_caps_aging_at_five(monkeypatch):
    metrics = _flow_metrics(
        aging_wip=[
            AgingItem(task_id=str(i), title=f"Item {i}", status="todo", days_in_status=float(i))
            for i in range(7)
        ]
    )
    client, _ = await _run_flow(monkeypatch, metrics)
    reply = client.sent[0][1]
    assert reply.count("⏳") == 5
    assert "Item 5" not in reply and "Item 6" not in reply
    assert len(reply) <= 4000


async def test_flow_stage_waits_top3_by_p50(monkeypatch):
    metrics = _flow_metrics(
        stage_waits=[
            StageWait(status="review", p50_days=3.1, count=9),
            StageWait(status="in_progress", p50_days=2.4, count=12),
            StageWait(status="code_review", p50_days=1.1, count=5),
            StageWait(status="blocked", p50_days=0.3, count=2),
        ]
    )
    client, _ = await _run_flow(monkeypatch, metrics)
    reply = client.sent[0][1]
    assert "⏱ Where the time goes: review 3.1d · in_progress 2.4d · code_review 1.1d" in reply
    assert "blocked" not in reply


async def test_flow_stage_waits_empty_no_line(monkeypatch):
    client, _ = await _run_flow(monkeypatch, _flow_metrics())
    assert "Where the time goes" not in client.sent[0][1]


async def test_help_lists_flow(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    assert "/flow" in client.sent[0][1]


# ------------------------------------------------------------------
# /decisions (issue #99)
# ------------------------------------------------------------------

_NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


def _decision(
    i, *, id=None, type="coding_pr", state="pending_review", escalated=False, hours=3, summary=None
) -> DecisionItem:
    return DecisionItem(
        id=id or str(i),
        type=type,
        state=state,
        scope="project",
        escalated=escalated,
        summary=summary or f"Review the AI pull request for 'Task {i}'",
        created_at=(_NOW - timedelta(hours=hours)).replace(tzinfo=None),  # naive = UTC
    )


def test_decisions_empty_queue():
    assert commands._render_decisions([], "", _NOW) == "Nothing waiting on you 🎉"


def test_decisions_rows_keep_order_with_escalation_flag_and_age():
    items = [_decision(1, type="stale_blocker", escalated=True), _decision(2, hours=48)]
    reply = commands._render_decisions(items, "", _NOW)
    assert reply.split("\n") == [
        "📥 2 waiting on you",
        "⚠️ Stuck Review the AI pull request for 'Task 1' · 3h #1",
        "PR Review the AI pull request for 'Task 2' · 2d #2",
    ]


def test_decisions_counts_only_pending_and_caps_rows():
    items = [_decision(i) for i in range(10)]
    reply = commands._render_decisions(items, "http://192.168.1.20:3002", _NOW)
    lines = reply.split("\n")
    assert lines[0] == "📥 10 waiting on you"
    assert lines[-2] == "+2 more"
    assert lines[-1] == "→ http://192.168.1.20:3002 — decide on the Proposals page or /approve|/reject <id>"
    assert len(lines) == 11  # header + 8 rows + "+2 more" + footer
    assert "Task 8" not in reply and "Task 9" not in reply


def test_decisions_header_counts_only_pending():
    reply = commands._render_decisions(
        [_decision(1), _decision(2, state="approved")], "", _NOW
    )
    assert reply.split("\n")[0] == "📥 1 waiting on you"
    assert "+0 more" not in reply


def test_decisions_pending_rows_carry_short_id_approved_do_not():
    reply = commands._render_decisions(
        [_decision(1, id="a1b2c3d4-1234-4abc-8def-0123456789ab"), _decision(2, state="approved")],
        "",
        _NOW,
    )
    pending, approved = reply.split("\n")[1:]
    assert pending.endswith(" #a1b2c3d4")
    assert "#" not in approved


def test_decisions_unknown_type_falls_back_and_truncates_summary():
    reply = commands._render_decisions(
        [_decision(0, type="mystery_thing", summary="L" * 300)], "", _NOW
    )
    assert "mystery thing L" in reply
    assert "L" * 160 in reply and "L" * 161 not in reply


async def test_decisions_route_renders_queue(monkeypatch):
    async def _items(session):
        return [_decision(1), _decision(2)]

    monkeypatch.setattr(commands, "decision_items", _items)
    monkeypatch.setattr(settings, "app_public_url", "")
    client, recorded = await _run(monkeypatch, "/decisions")
    assert not recorded
    assert client.sent[0][1].startswith("📥 2 waiting")


async def test_decisions_unlinked_chat(monkeypatch):
    async def _forbidden(session):
        raise AssertionError("unlinked chats must not read the queue")

    monkeypatch.setattr(commands, "decision_items", _forbidden)
    client, _ = await _run(monkeypatch, "/decisions", member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_help_lists_decisions(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    assert "/decisions" in client.sent[0][1]


# ------------------------------------------------------------------
# /approve + /reject (issue #101)
# ------------------------------------------------------------------

DECISION_MSG = {"type": "invalidate", "keys": [["agent-proposals"], ["decisions"]]}


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/approve #A1B2C3D4 ship it", ("approve", "a1b2c3d4", "ship it")),
        ("/reject a1b2c3d4 too risky now", ("reject", "a1b2c3d4", "too risky now")),
        ("/approve a1b2c3d4", ("approve", "a1b2c3d4", "")),
        ("/approve@northwind_bot a1b2c3d4", ("approve", "a1b2c3d4", "")),
        ("/approve", None),  # no id
        ("/reject a1b2c3d4", None),  # reject needs a reason
        ("/approve xyz1", None),  # non-hex
        ("/approve a1b", None),  # too short to be a uuid prefix
        ("/approve a1b2c3d4-1234", None),  # a dashed uuid is not a short id
    ],
)
def test_parse_decision(text, expected):
    assert telegram_bot._parse_decision(text) == expected


def _pending(i=1) -> Proposal:
    return Proposal(
        id=f"{i:08x}-1234-4abc-8def-0123456789ab",
        type="scope_cut",
        state="pending_review",
        content={},
        reasoning="Cut the loyalty batch · 2d",
    )


def _session_returning(rows, runs=(), titles=()):
    """The pending-proposal read answers ``rows``, then the linked runs, then the
    task titles (the echo's two joins); the last answer repeats."""

    reads = [list(rows), list(runs), list(titles)]

    class _Result:
        def scalars(self):
            return self

        def all(self):
            return reads.pop(0) if len(reads) > 1 else reads[0]

    return SimpleNamespace(execute=lambda stmt: _async(_Result()))


def _db_guard(stmt):
    raise AssertionError("this path must not reach the DB")


async def _run_decide(monkeypatch, text, rows, *, member=True, result=None, runs=(), titles=()):
    calls, published = [], []

    async def _apply(session, proposal_id, *, approve, reason, reviewer):
        calls.append(dict(approve=approve, reason=reason, reviewer=reviewer))
        return rows[0] if rows else None  # the real apply_decision returns the refreshed proposal

    async def _publish(msg):
        published.append(msg)

    monkeypatch.setattr(telegram_bot, "apply_decision", _apply)
    monkeypatch.setattr(telegram_bot, "publish_event", _publish)
    if result is not None:
        rows[0].execution_result = result
    client, _ = await _run(
        monkeypatch, text, member=member, session=_session_returning(rows, runs, titles)
    )
    return client.sent[0][1], calls, published


async def test_approve_from_chat_echoes_the_queue_sentence_with_the_verdict(monkeypatch):
    pr = _pending()
    pr.type = "coding_pr"
    run = AgentRun(
        id="r1",
        task_id="t1",
        status="pr_open",
        proposal_id=pr.id,
        result={
            "criteria": [
                {"met": True, "note": ""},
                {"met": True, "note": ""},
                {"met": None, "note": "only the pipeline can show it"},
            ]
        },
    )
    reply, calls, _ = await _run_decide(
        monkeypatch, "/approve 00000001", [pr], runs=[run], titles=[("t1", "CDN PoC")]
    )
    assert (
        reply == "✅ Approved #00000001 — Review the AI pull request for 'CDN PoC'"
        " — spec check: 2 of 3 criteria met"
    )
    assert calls == [dict(approve=True, reason="", reviewer="Sarah Chen")]
    # A coding PR from before #159 (no run, no title) echoes the bare sentence.
    reply, _, _ = await _run_decide(monkeypatch, "/approve 00000001", [pr])
    assert reply == "✅ Approved #00000001 — Review the AI pull request for 'a task'"


async def test_approve_from_chat_applies_decision_and_publishes(monkeypatch):
    reply, calls, published = await _run_decide(monkeypatch, "/approve 00000001 ship it", [_pending()])
    assert calls == [dict(approve=True, reason="ship it", reviewer="Sarah Chen")]
    assert published == [DECISION_MSG]
    assert reply == "✅ Approved #00000001 — Cut the loyalty batch · 2d"


async def test_approve_from_chat_reports_what_moved_on_the_tracker(monkeypatch):
    receipt = {
        "action": "apply_in_tracker",
        "targetSprint": "Sprint 24",
        "moved": ["#42", "#43"],
        "items": [{"item": "#77", "title": "Loyalty batch"}],
    }
    reply, _, _ = await _run_decide(monkeypatch, "/approve 00000001", [_pending()], result=receipt)
    assert reply.endswith(
        "\n↗ Moved 2 item(s) out of Sprint 24 on mock — still to move by hand: #77"
    )
    plan = _pending()
    plan.type = "sprint_planning"
    reply, _, _ = await _run_decide(monkeypatch, "/approve 00000001", [plan], result=receipt)
    assert reply.endswith(
        "\n↗ Moved 2 item(s) into Sprint 24 on mock — still to move by hand: #77"
    )
    reply, _, _ = await _run_decide(
        monkeypatch, "/approve 00000001", [_pending()], result={**receipt, "items": []}
    )
    assert reply.endswith("\n↗ Moved 2 item(s) out of Sprint 24 on mock")
    # a demo / Azure DevOps approval leaves no tracker line, and neither does a plain one
    reply, _, _ = await _run_decide(
        monkeypatch, "/approve 00000001", [_pending()], result={"action": "apply_in_ado"}
    )
    assert reply == "✅ Approved #00000001 — Cut the loyalty batch · 2d"


async def test_approve_from_chat_names_why_each_ref_stayed(monkeypatch):
    receipt = {
        "action": "apply_in_tracker",
        "targetSprint": "Sprint 24",
        "moved": ["#42"],
        "items": [{"item": r} for r in ("#77", "#78", "#79")],
        "skipped": ["#77: not on the tracker"],
        "failed": ["#78: error: " + "x" * 100, "#79: error: 404 Not Found"],
    }
    reply, _, _ = await _run_decide(monkeypatch, "/approve 00000001", [_pending()], result=receipt)
    assert reply.endswith(
        "\n↗ Moved 1 item(s) out of Sprint 24 on mock — still to move by hand: "
        "#77 (not on the tracker), #78 (" + "x" * 57 + "…), #79 (404 Not Found)"
    )
    # a ref with no reason row (never attempted) stays bare
    reply, _, _ = await _run_decide(
        monkeypatch,
        "/approve 00000001",
        [_pending()],
        result={**receipt, "skipped": ["#77: not on the tracker"], "failed": []},
    )
    assert reply.endswith("still to move by hand: #77 (not on the tracker), #78, #79")


async def test_reject_from_chat_stores_reason(monkeypatch):
    reply, calls, published = await _run_decide(
        monkeypatch, "/reject #00000001 too risky", [_pending()]
    )
    assert calls == [dict(approve=False, reason="too risky", reviewer="Sarah Chen")]
    assert published == [DECISION_MSG]
    assert reply == "🚫 Rejected #00000001 — Cut the loyalty batch · 2d"


async def test_decide_from_chat_no_match_or_ambiguous(monkeypatch):
    reply, calls, published = await _run_decide(monkeypatch, "/approve 00000001", [])
    assert reply == "No pending proposal #00000001 — run /decisions"
    reply, calls, published = await _run_decide(
        monkeypatch, "/approve 0000", [_pending(1), _pending(2)]
    )
    assert reply == "Ambiguous #0000 — use more characters"
    assert calls == [] and published == []


async def test_decide_from_chat_malformed_shows_usage(monkeypatch):
    guard = SimpleNamespace(execute=_db_guard)
    client, _ = await _run(monkeypatch, "/approve", session=guard)
    assert client.sent[0][1] == "Usage: /approve <id> [reason] — ids are listed by /decisions"
    client, _ = await _run(monkeypatch, "/reject 00000001", session=guard)
    assert client.sent[0][1] == "Usage: /reject <id> <reason>"


async def test_decide_from_chat_unlinked_chat(monkeypatch):
    client, _ = await _run(
        monkeypatch, "/approve 00000001", member=False, session=SimpleNamespace(execute=_db_guard)
    )
    assert "/start <code>" in client.sent[0][1]


async def test_help_lists_decide_commands(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    assert "/approve <id> [reason]" in client.sent[0][1]
    assert "/reject <id> <reason>" in client.sent[0][1]


class _DecisionSession:
    def __init__(self, proposal):
        self.proposal = proposal

    async def execute(self, stmt):
        return SimpleNamespace(scalar_one_or_none=lambda: self.proposal)

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass


async def test_apply_decision_records_reviewer_and_guards_state():
    p = _pending()
    session = _DecisionSession(p)
    out = await apply_decision(
        session, UUID(p.id), approve=False, reason=None, reviewer="Sarah Chen"
    )
    assert out is p and p.state == "rejected" and p.reviewed_by == "Sarah Chen"
    assert p.execution_result == {"rejection_reason": "No reason provided"}
    with pytest.raises(ValueError):
        await apply_decision(session, UUID(p.id), approve=True, reason=None, reviewer="x")
    with pytest.raises(LookupError):
        await apply_decision(_DecisionSession(None), UUID(p.id), approve=True, reason=None, reviewer="x")


# ------------------------------------------------------------------
# /report (issue #195): the Friday text on demand
# ------------------------------------------------------------------

_REPORT_ROWS = {
    "until": datetime(2026, 12, 18, 9, tzinfo=timezone.utc),  # a Friday, 09:00Z
    "sprint": None,
    "done_this_week": 5,
    "done_last_week": 3,
    "finished_tasks": 0,
    "agent_done_tasks": 0,
    "agent_share": None,
    "review_threshold_days": settings.review_aging_days,
    "review_stuck": 0,
    "review_oldest_days": None,
    "blockers_total": 0,
    "blockers": [],
    "waiting": 0,
    "waiting_escalated": 0,
    "waiting_oldest_hours": None,
}


async def _run_report(monkeypatch, *, member=True):
    async def _rows(session):
        return _REPORT_ROWS

    monkeypatch.setattr(commands, "sprint_report_rows", _rows)
    client, recorded = await _run(monkeypatch, "/report", member=member)
    return client, recorded


async def test_report_answers_with_the_weekly_text(monkeypatch):
    client, recorded = await _run_report(monkeypatch)
    assert not recorded  # a read, never a standup answer
    assert client.sent[0][1] == render_sprint_report(_REPORT_ROWS)
    assert client.sent[0][1].startswith("📅 Weekly report 12 Dec–18 Dec — no active sprint")


async def test_report_unlinked_chat(monkeypatch):
    client, _ = await _run_report(monkeypatch, member=False)
    assert "/start <code>" in client.sent[0][1]


async def test_help_lists_report(monkeypatch):
    client, _ = await _run(monkeypatch, "/help")
    assert "/report — the week's numbers" in client.sent[0][1]
