"""Pure tests for the sprint-at-risk watchdog (issue #63).

No network, no DB: ``create_task_session`` is patched to a fake session whose
queries return canned results in order, ``forecast`` is monkeypatched
(module-level import on purpose), Redis is an in-memory fake, and the
Telegram client is recorded, never sent.
"""

import uuid
from datetime import timedelta

from app.config import settings, team_today
from app.integrations import notify
from app.models.sprint import Sprint
from app.models.team import TeamMember
from app.tasks import sprint_tasks


class FakeResult:
    def __init__(self, scalar=None, scalars=()):
        self._scalar = scalar
        self._scalars = list(scalars)

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return list(self._scalars)


class FakeSession:
    def __init__(self, results):
        self._results = list(results)
        self.commits = 0

    async def execute(self, stmt):
        assert self._results, f"unexpected extra query: {stmt}"
        return self._results.pop(0)

    async def commit(self):
        self.commits += 1


def _fake_ctx(results):
    session = FakeSession(results)

    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    return _Ctx()


class FakeRedis:
    """Just enough async Redis (str values) for the episode marker."""

    def __init__(self, data=None):
        self.data = dict(data or {})
        self.ex = None

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value
        self.ex = ex

    async def delete(self, key):
        self.data.pop(key, None)

    async def aclose(self):
        pass


def _sprint(name="Sprint 2403", days_left=10):
    return Sprint(id=str(uuid.uuid4()), name=name,
                  start_date=team_today() - timedelta(days=4),
                  end_date=team_today() + timedelta(days=days_left),
                  status="active")


def _member(name, chat_id):
    return TeamMember(id=str(uuid.uuid4()), name=name,
                      email=f"{name.split()[0].lower()}@northwind.dev",
                      telegram_chat_id=chat_id)


async def _run(monkeypatch, *, sprint=None, payload=None, members=(),
              redis_data=None, threshold=50):
    sprint = sprint or _sprint()
    monkeypatch.setattr(settings, "sprint_risk_threshold", threshold)
    monkeypatch.setattr(settings, "telegram_bot_token", "t")
    monkeypatch.setattr(sprint_tasks, "create_task_session",
                        lambda: _fake_ctx(
                            [FakeResult(scalar=sprint), FakeResult(scalars=members)]
                        ))

    async def fake_forecast(session, sprint_id):
        return payload

    monkeypatch.setattr(sprint_tasks, "forecast", fake_forecast)
    redis = FakeRedis(redis_data)
    monkeypatch.setattr(sprint_tasks, "get_redis", lambda: redis)
    sent = []

    class FakeTelegram:
        def __init__(self, token):
            pass

        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    class FakeWebex:
        def __init__(self, token, base_url=None):
            pass

        async def send_to_email(self, email, text):
            sent.append((email, text))

    monkeypatch.setattr(notify, "TelegramClient", FakeTelegram)
    monkeypatch.setattr(notify, "WebexClient", FakeWebex)
    result = await sprint_tasks.check_sprint_risk()
    return result, sent, redis


async def test_no_active_sprint_skips(monkeypatch):
    # Empty fake session: any query would assert "unexpected extra query".
    monkeypatch.setattr(settings, "sprint_risk_threshold", 50)
    monkeypatch.setattr(
        sprint_tasks, "create_task_session",
        lambda: _fake_ctx([FakeResult(scalar=None)]),
    )
    result = await sprint_tasks.check_sprint_risk()
    assert result == {"skipped": "no_active_sprint"}


async def test_done_or_thin_history_forecast_skips(monkeypatch):
    for payload in ({"done": True},
                    {"sufficient_history": False, "weekly_throughput": [0, 0, 1]}):
        result, sent, _ = await _run(monkeypatch, payload=payload)
        assert result == {"skipped": "no_projection"}
        assert not sent


async def test_healthy_probability_sends_nothing_and_clears_marker(monkeypatch):
    sprint = _sprint()
    result, sent, redis = await _run(
        monkeypatch, sprint=sprint,
        payload={"on_time_probability": 0.8, "p50_days": 7},
        members=[_member("Sarah Chen", "42")],
        redis_data={f"sprint_risk:{sprint.id}": "1"},
    )
    assert result == {"status": "ok", "on_time_probability": 80}
    assert not sent and f"sprint_risk:{sprint.id}" not in redis.data


async def test_at_risk_dms_each_linked_member_once(monkeypatch):
    sprint = _sprint()
    sarah, tom = _member("Sarah Chen", "42"), _member("Tom Okafor", "43")
    result, sent, redis = await _run(
        monkeypatch, sprint=sprint,
        payload={"on_time_probability": 0.3, "p50_days": 14},
        members=[sarah, tom],
    )
    assert result["status"] == "at_risk" and result["alerted"] and result["sent"] == 2
    assert [c for c, _ in sent] == ["42", "43"]
    assert 'Sprint "Sprint 2403" at risk: 30% on-time' in sent[0][1]
    assert "p50 14d vs 10d left" in sent[0][1]
    assert "/forecast" in sent[0][1]
    assert redis.data == {f"sprint_risk:{sprint.id}": "1"}
    assert redis.ex == 30 * 24 * 3600


async def test_at_risk_dms_webex_only_member_by_email(monkeypatch):
    # No chat id, real email, Webex live → the alert still reaches them (issue #74).
    monkeypatch.setattr(settings, "webex_bot_token", "x")
    monkeypatch.setattr(settings, "webex_live", True)
    result, sent, redis = await _run(
        monkeypatch, payload={"on_time_probability": 0.3, "p50_days": 14},
        members=[_member("Sarah Chen", None)],
    )
    assert result["sent"] == 1 and result["skipped"] == []
    assert sent[0][0] == "sarah@northwind.dev" and "/forecast" in sent[0][1]
    assert redis.ex == 30 * 24 * 3600


async def test_second_call_within_episode_sends_nothing(monkeypatch):
    sprint = _sprint()
    sarah = _member("Sarah Chen", "42")
    risk = {"on_time_probability": 0.3, "p50_days": 14}
    first, sent1, redis = await _run(monkeypatch, sprint=sprint, payload=risk,
                                     members=[sarah])
    assert first["alerted"] and len(sent1) == 1
    second, sent2, _ = await _run(monkeypatch, sprint=sprint, payload=risk,
                                  members=[sarah], redis_data=redis.data)
    assert second == {"status": "at_risk", "alerted": False}
    assert not sent2


async def test_recovery_then_new_drop_alerts_again(monkeypatch):
    sprint = _sprint()
    sarah = _member("Sarah Chen", "42")
    risk = {"on_time_probability": 0.3, "p50_days": 14}
    healthy = {"on_time_probability": 0.9, "p50_days": 5}
    _, sent1, redis = await _run(monkeypatch, sprint=sprint, payload=risk,
                                 members=[sarah])
    assert len(sent1) == 1
    _, _, redis = await _run(monkeypatch, sprint=sprint, payload=healthy,
                             members=[sarah], redis_data=redis.data)
    assert not redis.data  # episode closed
    _, sent3, _ = await _run(monkeypatch, sprint=sprint, payload=risk,
                             members=[sarah], redis_data=redis.data)
    assert len(sent3) == 1  # fresh episode re-alerts


async def test_threshold_zero_skips_entirely(monkeypatch):
    result, sent, redis = await _run(monkeypatch, threshold=0)
    assert result == {"skipped": "disabled"}
    assert not sent and not redis.data
