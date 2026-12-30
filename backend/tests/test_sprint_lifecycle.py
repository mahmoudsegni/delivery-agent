"""Sprint lifecycle moves — /sprints/{id}/activate and /complete (issue #156),
/cancel on top of them.

No network, no DB. A queue-backed session answers get_sprint, then the velocity
sum; ConfidenceService.snapshot_sprint is replaced by a recorder that notes
the sprint's status *at call time* — the sprint object is shared with the
service, so "active" there means the point was taken before the flip. The
cancel route reads the sprint once more before the service does (it needs the
status to decide on the snapshot), so its sessions carry the sprint twice.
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


def _cancel_db(sprint):
    # get_sprint runs in the route (to decide on the snapshot) and again in
    # the service; the second answer is the sprint again, never the velocity sum.
    db = _Session(sprint)
    db.answers[1] = _Result(one=sprint)
    return db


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


# ---- cancel ----


@pytest.mark.parametrize("status", ["completed", "cancelled"])
async def test_cancel_refuses_a_finished_sprint(status):
    db = _Session(_sprint(status))
    with pytest.raises(
        ValueError,
        match=f"Can only cancel sprints in 'planning' or 'active' status, got: {status}",
    ):
        await SprintService(db).cancel_sprint(SPRINT_ID)
    assert len(db.stmts) == 1  # refused before any write
    assert db.commits == 0


@pytest.mark.parametrize("status", ["planning", "active"])
async def test_cancel_marks_the_sprint_and_asks_for_no_velocity(status):
    db = _Session(_sprint(status))
    assert (await SprintService(db).cancel_sprint(SPRINT_ID)).status == "cancelled"
    assert len(db.stmts) == 1  # no velocity sum — a cancelled sprint earns none


def test_cancel_route_snapshots_an_active_sprint_first(monkeypatch):
    sprint = _sprint()
    seen = _recorder(monkeypatch, sprint)
    db = _cancel_db(sprint)
    r = _post(db, "cancel")
    assert r.status_code == 200, r.text
    assert (r.json()["status"], r.json()["velocity"]) == ("cancelled", None)
    assert seen == ["active"]  # the point is taken before the flip
    assert db.commits == 1


def test_cancel_route_takes_no_snapshot_for_a_planning_sprint(monkeypatch):
    sprint = _sprint("planning")
    seen = _recorder(monkeypatch, sprint)
    r = _post(_cancel_db(sprint), "cancel")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert seen == []


def test_cancel_route_maps_the_refusal_to_400(monkeypatch):
    seen = _recorder(monkeypatch, _sprint("completed"))
    r = _post(_cancel_db(_sprint("completed")), "cancel")
    assert r.status_code == 400
    assert (
        r.json()["detail"]
        == "Can only cancel sprints in 'planning' or 'active' status, got: completed"
    )
    assert seen == []


def test_cancel_route_maps_a_missing_sprint_to_404(monkeypatch):
    seen = _recorder(monkeypatch, _sprint())
    r = _post(_cancel_db(None), "cancel")
    assert r.status_code == 404
    assert r.json()["detail"] == f"Sprint not found: {SPRINT_ID}"
    assert seen == []
