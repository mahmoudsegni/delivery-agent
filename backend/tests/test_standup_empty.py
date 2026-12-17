"""A day everyone is out opens no standup round (issue #145).

No network, no DB: ``members_to_prompt`` is canned to ``[]`` and the session
forbids every write, so the early return is the only way through.
"""

from contextlib import asynccontextmanager

from fastapi.testclient import TestClient

from app.database import get_db
from app.integrations import standup_state
from app.main import app
from app.services.standup_service import StandupService
from app.tasks import standup_tasks


class StrictSession:
    """Any write is a failure: nobody to prompt means nothing to create."""

    def add(self, obj):
        raise AssertionError(f"start_round added {obj!r}")

    async def flush(self):
        raise AssertionError("start_round flushed")

    async def commit(self):
        raise AssertionError("start_round committed")


def _boom(*_args, **_kwargs):
    raise AssertionError("a DM, a Redis write or the cutoff was reached")


def _nobody_to_prompt(monkeypatch):
    async def _nobody(self):
        return []

    monkeypatch.setattr(StandupService, "members_to_prompt", _nobody)
    monkeypatch.setattr(standup_state, "get_redis", _boom)
    guard = type("Guard", (), {"delay": staticmethod(_boom), "apply_async": staticmethod(_boom)})
    monkeypatch.setattr(standup_tasks, "send_standup_question", guard)
    monkeypatch.setattr(standup_tasks, "close_standup_round", guard)


async def test_start_round_returns_none_and_writes_nothing(monkeypatch):
    _nobody_to_prompt(monkeypatch)
    round_, members = await StandupService(StrictSession()).start_round()
    assert round_ is None
    assert members == []


async def test_start_task_skips_without_dm_or_cutoff(monkeypatch):
    _nobody_to_prompt(monkeypatch)

    @asynccontextmanager
    async def _session():
        yield StrictSession()

    monkeypatch.setattr(standup_tasks, "create_task_session", _session)
    assert await standup_tasks._start("scheduled") == {"skipped": "everyone_out"}


def test_manual_start_answers_409_and_enqueues_nothing(monkeypatch):
    _nobody_to_prompt(monkeypatch)

    async def _override():
        yield StrictSession()

    app.dependency_overrides[get_db] = _override
    try:
        r = TestClient(app).post("/api/v1/standup/start")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "Nobody to ask — everyone with recent work is out or unavailable"
