"""The daily confidence snapshot — ``confidence_tasks.py``, the beat job behind the
Sprint page's confidence trend — was imported by no test (the untested-module scan
after #169: 47 lines, ``_snapshot_all`` and its Celery task). The service it fronts
has its own suite; what was unpinned is the glue: the active-sprint query, one
``snapshot_sprint`` per sprint in query order, the count of REAL snapshots (a
sprint with no tasks answers ``None`` and is skipped), ONE commit for the whole
sweep that a raising sprint never reaches (the task's autoretry reruns it), and
the beat's wiring to the registered task.

No network, no DB, no broker. ``create_task_session`` and ``ConfidenceService``
are looked up as module globals at call time, so both are replaced on the module
with a recording fake; the registered task is called inline (Celery's eager path
touches neither broker nor backend).
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from celery.schedules import crontab

from app.config import settings
from app.tasks import confidence_tasks
from app.tasks.celery_app import _crontab_from_str, celery_app
from test_sprint_lifecycle import _sql

NAME = "app.tasks.confidence_tasks.snapshot_active_sprints"


class _Sess:
    def __init__(self, sprints):
        self.sprints, self.stmts, self.commits = sprints, [], 0

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.sprints)))

    async def commit(self):
        self.commits += 1


def _sprints(*ids):
    return [SimpleNamespace(id=i) for i in ids]


def _rig(monkeypatch, sprints, answers):
    """``answers``: sprint id -> what ``snapshot_sprint`` returns (an Exception raises)."""
    session = _Sess(sprints)
    asked, dbs = [], []

    @asynccontextmanager
    async def _session():
        yield session

    class _Svc:
        def __init__(self, db):
            self.db = db
            dbs.append(db)

        async def snapshot_sprint(self, sprint_id):
            asked.append(sprint_id)
            answer = answers[sprint_id]
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(confidence_tasks, "create_task_session", _session)
    monkeypatch.setattr(confidence_tasks, "ConfidenceService", _Svc)
    return session, asked, dbs


async def test_every_active_sprint_is_asked_once_and_only_real_snapshots_count(monkeypatch):
    snap = SimpleNamespace(confidence_value=71)
    session, asked, dbs = _rig(
        monkeypatch, _sprints("s1", "s2", "s3"), {"s1": snap, "s2": None, "s3": snap}
    )
    assert await confidence_tasks._snapshot_all() == {"active_sprints": 3, "snapshotted": 2}
    assert asked == ["s1", "s2", "s3"]  # query order, the id the row carries
    assert session.commits == 1  # one commit for the sweep, never one per sprint
    assert dbs == [session]  # the service is built ONCE, on the sweep's own session
    [stmt] = session.stmts
    sql = _sql(stmt)
    assert "WHERE sprints.status = 'active'" in sql and "LIMIT" not in sql


async def test_no_active_sprints_asks_nobody_and_still_commits_once(monkeypatch):
    session, asked, _ = _rig(monkeypatch, [], {})
    assert await confidence_tasks._snapshot_all() == {"active_sprints": 0, "snapshotted": 0}
    assert asked == [] and len(session.stmts) == 1 and session.commits == 1


async def test_a_raising_sprint_stops_the_sweep_before_the_commit(monkeypatch):
    # The session's own exit rolls back; the task's autoretry_for reruns the whole sweep.
    session, asked, _ = _rig(
        monkeypatch,
        _sprints("s1", "s2", "s3"),
        {"s1": object(), "s2": RuntimeError("factors blew up"), "s3": object()},
    )
    with pytest.raises(RuntimeError, match="factors blew up"):
        await confidence_tasks._snapshot_all()
    assert asked == ["s1", "s2"] and session.commits == 0


def test_the_registered_task_runs_the_sweep_inline_with_the_app_limits(monkeypatch):
    async def _sweep():
        return {"active_sprints": 1, "snapshotted": 1}

    monkeypatch.setattr(confidence_tasks, "_snapshot_all", _sweep)
    assert confidence_tasks.snapshot_active_sprints() == {"active_sprints": 1, "snapshotted": 1}
    task = celery_app.tasks[NAME]  # the registry's object; the module name is its PromiseProxy
    assert task == confidence_tasks.snapshot_active_sprints and task.name == NAME
    assert task.max_retries == 2 and task.autoretry_for == (Exception,) and task.retry_backoff
    assert (task.soft_time_limit, task.time_limit) == (300, 360)  # the app's, inherited


def test_the_beat_entry_points_at_the_registered_task():
    entry = celery_app.conf.beat_schedule["daily-confidence-snapshot"]
    assert entry["task"] == NAME
    schedule = entry["schedule"]
    assert isinstance(schedule, crontab)
    from_setting = _crontab_from_str(settings.confidence_snapshot_cron)
    assert (schedule.minute, schedule.hour) == (from_setting.minute, from_setting.hour)
