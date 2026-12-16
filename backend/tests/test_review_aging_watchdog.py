"""Pure tests for the review-aging watchdog (issue #149).

No network, no DB: ``create_task_session`` is patched to a fake session whose
one query returns canned ``(Task, entered)`` rows, Redis is an in-memory fake,
the clock is fixed, and ``notify_members`` is recorded on the task module
(it is imported by name — patching ``notify.notify_members`` reaches nothing).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models.task import Task
from app.tasks import review_tasks

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


class _Clock:
    """Stands in for the module's ``datetime``: a fixed clock."""

    @staticmethod
    def now(tz=None):
        return NOW


class FakeResult:
    def __init__(self, rows=()):
        self._rows = list(rows)

    def all(self):
        return self._rows


class FakeSession:
    def __init__(self, results):
        self._results = list(results)

    async def execute(self, stmt):
        assert self._results, f"unexpected extra query: {stmt}"
        return self._results.pop(0)


def _fake_ctx(results):
    class _Ctx:
        async def __aenter__(self):
            return FakeSession(results)

        async def __aexit__(self, *exc):
            return False

    return _Ctx()


class FakeRedis:
    def __init__(self, data=None):
        self.data = dict(data or {})
        self.ex = None

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value
        self.ex = ex

    async def aclose(self):
        pass


def _row(days, title, external_id="4130", local_id=None):
    task = Task(id=local_id or str(uuid.uuid4()), external_id=external_id, title=title)
    return task, NOW - timedelta(days=days)


async def _run(monkeypatch, rows, *, redis_data=None, threshold=2):
    monkeypatch.setattr(settings, "review_aging_days", threshold)
    monkeypatch.setattr(review_tasks, "datetime", _Clock)
    monkeypatch.setattr(review_tasks, "create_task_session", lambda: _fake_ctx([FakeResult(rows)]))
    redis = FakeRedis(redis_data)
    monkeypatch.setattr(review_tasks, "get_redis", lambda: redis)
    sent = []

    async def fake_notify(session, text):
        sent.append(text)
        return {"sent": 1, "skipped": []}

    monkeypatch.setattr(review_tasks, "notify_members", fake_notify)
    return await review_tasks.check_review_aging(), sent, redis


async def test_disabled_skips_before_any_query(monkeypatch):
    # Empty fake session: any query would assert "unexpected extra query".
    result, sent, _ = await _run(monkeypatch, [], threshold=0)
    assert result == {"skipped": "disabled"}
    assert not sent


async def test_nothing_stuck_is_ok_and_touches_no_redis(monkeypatch):
    monkeypatch.setattr(review_tasks, "get_redis", lambda: pytest.fail("redis touched"))
    result, sent, _ = await _run(monkeypatch, [_row(1.5, "Fix 1")])
    assert result == {"status": "ok", "stuck": 0}
    assert not sent


async def test_stuck_items_dm_once_a_day_with_the_oldest_first(monkeypatch):
    rows = [_row(1.5, "Fix 1", "4101"),
            _row(4.25, "Fix 2", "4130"),
            _row(2, "Fix 3", external_id=None, local_id="00000003-0000-0000-0000-000000000000")]
    result, sent, redis = await _run(monkeypatch, rows)
    assert result == {"status": "aging", "alerted": True, "stuck": 2, "sent": 1, "skipped": []}
    assert sent == ["👀 Review aging: 2 items in review 2+d — #4130 Fix 2 (4.2d) "
                    "· #00000003 Fix 3 (2.0d) — /flow for the board"]
    assert redis.data == {"review_aging_alert": "2026-12-16"}
    assert redis.ex == 48 * 3600


async def test_a_same_day_marker_quiets_the_second_tick(monkeypatch):
    result, sent, redis = await _run(monkeypatch, [_row(3, "Fix 1")],
                                     redis_data={"review_aging_alert": "2026-12-16"})
    assert result == {"status": "aging", "alerted": False, "stuck": 1}
    assert not sent and redis.ex is None


async def test_seven_stuck_rows_cap_at_five(monkeypatch):
    rows = [_row(d, f"Fix {i}", str(4100 + i)) for i, d in enumerate(range(9, 2, -1))]
    result, sent, _ = await _run(monkeypatch, rows)
    assert result["stuck"] == 7
    assert "7 items" in sent[0] and "+2 more" in sent[0]
    assert "#4100 Fix 0 (9.0d)" in sent[0] and "#4104 Fix 4 (5.0d)" in sent[0]
    assert "#4106" not in sent[0]


async def test_one_stuck_item_reads_in_the_singular(monkeypatch):
    _, sent, _ = await _run(monkeypatch, [_row(3, "Fix 1")])
    assert "1 item in review" in sent[0]
