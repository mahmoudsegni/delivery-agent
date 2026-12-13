"""Pure tests for the health endpoint (issue #39): no network, no DB.

Same philosophy as test_release_notes: dependency_overrides swaps get_db for
a fake that replays canned results in call order (SELECT 1, the SyncState
lookup, then the beat heartbeat lookup), so the 200/503 contract is what
gets asserted.
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.models.app_setting import AppSetting
from app.models.sync_state import SyncState
from app.services.dashboard_service import DashboardService
from app.tasks.celery_app import celery_app
from app.tasks.heartbeat_tasks import BEAT_HEARTBEAT_KEY


class FakeResult:
    """Just enough of a SQLAlchemy result: one row or None."""

    def __init__(self, row=None):
        self.row = row

    def scalar_one_or_none(self):
        return self.row


class FakeDB:
    """AsyncSession stand-in: pops one canned result per execute(), in order."""

    def __init__(self, results):
        self._results = list(results)

    async def execute(self, query):
        return self._results.pop(0)


class DeadDB:
    async def execute(self, query):
        raise RuntimeError("connection refused")


def override(db):
    async def _override():
        yield db

    return _override


def sync_row(hours_ago=2.4):
    return SyncState(
        provider="mock",
        last_sync_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
        last_status="ok",
        last_error="boom: token expired",
        inserted_count=3,
        updated_count=1,
    )


def beat_row(seconds_ago=20, *, naive=False):
    at = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    if naive:
        at = at.replace(tzinfo=None)
    return AppSetting(key=BEAT_HEARTBEAT_KEY, value={"at": at.isoformat()})


def get_health(db):
    app.dependency_overrides[get_db] = override(db)
    try:
        return TestClient(app).get("/api/v1/health")
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def tokyo_local(monkeypatch):
    """CI hosts run in UTC: force another zone so 'naive means local' fails."""
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_ok_reports_db_and_sync_age():
    r = get_health(FakeDB([FakeResult(), FakeResult(sync_row(2.4)), FakeResult(beat_row(20))]))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok" and body["db"] == "ok"
    assert body["sync"]["provider"] == "mock"
    assert isinstance(body["sync"]["age_hours"], float)
    assert 2.3 <= body["sync"]["age_hours"] <= 2.5
    assert body["sync"]["last_status"] == "ok"
    assert body["sync"]["last_error"] == "boom: token expired"
    assert body["scheduler"]["ok"] is True
    assert 15 <= body["scheduler"]["age_seconds"] <= 25


def test_db_down_is_503_degraded():
    r = get_health(DeadDB())
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "degraded"
    assert body["db"] == "unreachable"
    assert "connection refused" in body["detail"]


def test_no_sync_rows_reports_null():
    r = get_health(FakeDB([FakeResult(), FakeResult(), FakeResult()]))
    assert r.status_code == 200
    body = r.json()
    assert body["db"] == "ok"
    assert body["sync"] is None
    assert body["scheduler"] is None


def test_stale_beat_heartbeat_is_503():
    r = get_health(FakeDB([FakeResult(), FakeResult(sync_row(2.4)), FakeResult(beat_row(400))]))
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["status"] == "degraded"
    assert body["db"] == "ok"  # the DB is fine, only the scheduler is gone
    assert body["sync"]["provider"] == "mock"
    assert body["scheduler"]["ok"] is False
    assert 399 <= body["scheduler"]["age_seconds"] <= 401
    assert "heartbeat" in body["detail"]


@pytest.mark.parametrize("value", [None, {}, {"other": 1}])
def test_heartbeat_row_without_timestamp_reports_null(value):
    row = AppSetting(key=BEAT_HEARTBEAT_KEY, value=value)
    r = get_health(FakeDB([FakeResult(), FakeResult(), FakeResult(row)]))
    assert r.status_code == 200
    assert r.json()["scheduler"] is None


def test_naive_heartbeat_is_read_as_utc(tokyo_local):
    r = get_health(FakeDB([FakeResult(), FakeResult(), FakeResult(beat_row(20, naive=True))]))
    assert r.status_code == 200, r.text
    assert 15 <= r.json()["scheduler"]["age_seconds"] <= 25


def test_every_beat_job_lives_in_a_module_the_worker_imports():
    """A beat entry whose module is missing from ``include`` reaches the worker
    as an unregistered task — the scheduler would look alive and do nothing."""
    modules = celery_app.conf.include
    unimported = [
        entry["task"]
        for entry in celery_app.conf.beat_schedule.values()
        if entry["task"].rsplit(".", 1)[0] not in modules
    ]
    assert unimported == []
    assert "beat-heartbeat" in celery_app.conf.beat_schedule


def test_integrations_carries_the_scheduler_block():
    """The Command Center reads the same block through /dashboard/integrations
    (#124): the four canned results are the method's four queries in order —
    SyncState row, last brief date, last snapshot date, heartbeat row."""
    def health(beat):
        db = FakeDB([FakeResult(sync_row()), FakeResult(None), FakeResult(None), FakeResult(beat)])
        return asyncio.run(DashboardService(db).integration_health())

    stale = health(beat_row(400)).scheduler  # a SchedulerHealth model, not a dict
    assert stale is not None and stale.ok is False
    assert stale.age_seconds >= 400
    fresh = health(beat_row(20)).scheduler
    assert fresh is not None and fresh.ok is True
    assert fresh.last_beat_at.tzinfo is not None
    assert health(None).scheduler is None
