"""Sprint lifecycle moves — /sprints/{id}/activate and /complete (issue #156).

No network, no DB. A queue-backed session answers get_sprint, then the velocity
sum; ConfidenceService.snapshot_sprint is replaced by a recorder that notes
the sprint's status *at call time* — the sprint object is shared with the
service, so "active" there means the point was taken before the flip.
"""

from datetime import date, datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.database import get_db
from app.main import app
from app.models.sprint import Sprint
from app.services.confidence_service import ConfidenceService
from app.services.sprint_service import SprintService

SPRINT_ID = UUID("11111111-1111-1111-1111-111111111111")


class _Result:
    def __init__(self, one=None, scalar=None):
        self._one, self._scalar = one, scalar

    def scalar_one_or_none(self):
        return self._one

    def scalar(self):
        return self._scalar


class _Session:
    """Answers get_sprint, then the velocity sum; commit() counted."""

    def __init__(self, sprint, velocity=8):
        self.answers = [_Result(one=sprint), _Result(scalar=velocity)]
        self.stmts = []
        self.commits = 0

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return self.answers.pop(0)

    async def flush(self):
        pass

    async def refresh(self, obj):
        pass

    async def commit(self):
        self.commits += 1


def _sprint(status="active"):
    # Built without a session: the flush-time defaults SprintResponse validates
    # (id, capacity, timestamps) are set by hand.
    return Sprint(
        id=SPRINT_ID,
        name="Storefront Sprint 2404",
        status=status,
        capacity_hours=0,
        start_date=date(2026, 12, 7),
        end_date=date(2026, 12, 18),
        created_at=datetime(2026, 12, 1),
        updated_at=datetime(2026, 12, 1),
    )


def _sql(stmt):
    return " ".join(
        str(
            stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        ).split()
    )


def _recorder(monkeypatch, sprint):
    """Replaces snapshot_sprint; the list holds the sprint's status at each call."""
    seen = []

    async def record(self, sprint_id, on_date=None):
        seen.append(sprint.status)

    monkeypatch.setattr(ConfidenceService, "snapshot_sprint", record)
    return seen


def _post(db, action):
    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    try:
        return TestClient(app).post(f"/api/v1/sprints/{SPRINT_ID}/{action}")
    finally:
        app.dependency_overrides.clear()


# ---- SprintService ----


@pytest.mark.parametrize("status", ["planning", "completed"])
async def test_complete_refuses_anything_but_an_active_sprint(status):
    db = _Session(_sprint(status))
    with pytest.raises(
        ValueError, match=f"Can only complete sprints in 'active' status, got: {status}"
    ):
        await SprintService(db).complete_sprint(SPRINT_ID)
    assert len(db.stmts) == 1  # refused before the velocity query


async def test_complete_records_the_done_points_as_velocity():
    db = _Session(_sprint(), velocity=8)
    done = await SprintService(db).complete_sprint(SPRINT_ID)
    assert (done.status, done.velocity) == ("completed", 8)
    sql = _sql(db.stmts[1])
    # A UUID(as_uuid=False) column renders without hyphens under literal_binds,
    # so the id conjunct is pinned by name.
    assert "coalesce(sum(tasks.story_points), 0)" in sql
    assert "tasks.sprint_id = " in sql
    assert "tasks.status = 'done'" in sql


async def test_activate_moves_a_planning_sprint_to_active():
    db = _Session(_sprint("planning"))
    assert (await SprintService(db).activate_sprint(SPRINT_ID)).status == "active"


async def test_activate_refuses_a_sprint_that_already_runs():
    db = _Session(_sprint("active"))
    with pytest.raises(
        ValueError, match="Can only activate sprints in 'planning' status, got: active"
    ):
        await SprintService(db).activate_sprint(SPRINT_ID)


# ---- routes ----


def test_complete_route_snapshots_before_completing(monkeypatch):
    sprint = _sprint()
    seen = _recorder(monkeypatch, sprint)
    db = _Session(sprint)
    r = _post(db, "complete")
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["velocity"]) == ("completed", 8)
    assert seen == ["active"]  # the point is taken before the flip
    assert db.commits == 1


def test_activate_route_returns_the_activated_sprint(monkeypatch):
    sprint = _sprint("planning")
    seen = _recorder(monkeypatch, sprint)
    r = _post(_Session(sprint), "activate")
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["id"]) == ("active", str(SPRINT_ID))
    assert seen == []  # activation takes no snapshot


def test_activate_route_maps_the_refusal_to_400(monkeypatch):
    sprint = _sprint("active")
    seen = _recorder(monkeypatch, sprint)
    r = _post(_Session(sprint), "activate")
    assert r.status_code == 400
    assert r.json()["detail"] == "Can only activate sprints in 'planning' status, got: active"
    assert seen == []
