"""Sprint edit / delete — PATCH and DELETE /sprints/{id} (issue #163), and the
PATCH boundary rules of #167: a window that ends before it starts or a null
date is a 400 from the service (before the flush), a whitespace-only name a 422
from the schema on create and update alike.

No network, no DB. A queue-backed session (the lifecycle fakes) answers
get_sprint, then the two writes a delete makes; execute() and delete() are
logged in call order so the test can pin "snapshots, items, then the sprint".
"""

from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.database import get_db
from app.main import app
from app.schemas.sprint import SprintUpdate
from app.services.sprint_service import SprintNotFoundError, SprintService
from test_sprint_lifecycle import SPRINT_ID, _Result, _Session, _sprint, _sql


class _DeleteSession(_Session):
    """get_sprint, then the snapshot delete and the task unassign; log in order."""

    def __init__(self, sprint):
        super().__init__(sprint)
        self.answers.append(_Result())
        self.log = []

    async def execute(self, stmt):
        self.log.append(("execute", stmt))
        return await super().execute(stmt)

    async def delete(self, obj):
        self.log.append(("delete", obj))


class _EditSession(_Session):
    """get_sprint answered, flush counted — the window guard must fire before it."""

    def __init__(self, sprint):
        super().__init__(sprint)
        self.flushes = 0

    async def flush(self):
        self.flushes += 1


def _call(db, method, path=f"/api/v1/sprints/{SPRINT_ID}", **kw):
    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    try:
        return TestClient(app).request(method, path, **kw)
    finally:
        app.dependency_overrides.clear()


def _service_recorder(monkeypatch, seen):
    """Replaces SprintService.update_sprint; records the schema it was handed."""

    async def record(self, sprint_id, data):
        seen.append(data)
        return _sprint()

    monkeypatch.setattr(SprintService, "update_sprint", record)


# ---- PATCH ----


def test_patch_hands_the_service_only_the_fields_that_were_set(monkeypatch):
    seen = []
    _service_recorder(monkeypatch, seen)
    db = _Session(_sprint())
    r = _call(db, "PATCH", json={"name": "Sprint 2405", "end_date": "2026-12-25"})
    assert r.status_code == 200, r.text
    assert r.json()["id"] == str(SPRINT_ID)
    assert [d.model_dump(mode="json", exclude_unset=True) for d in seen] == [
        {"name": "Sprint 2405", "end_date": "2026-12-25"}
    ]
    assert (db.stmts, db.commits) == ([], 1)  # the lookup is the service's, not the route's


def test_patch_refuses_a_status_before_touching_the_database(monkeypatch):
    seen = []
    _service_recorder(monkeypatch, seen)
    db = _Session(_sprint())
    r = _call(db, "PATCH", json={"status": "completed"})
    assert r.status_code == 400
    assert r.json()["detail"] == "Status is not editable here — use activate or complete."
    assert (seen, db.stmts, db.commits) == ([], [], 0)


def test_patch_unknown_sprint_is_404(monkeypatch):
    async def missing(self, sprint_id, data):
        raise SprintNotFoundError(f"Sprint not found: {sprint_id}")

    monkeypatch.setattr(SprintService, "update_sprint", missing)
    db = _Session(_sprint())
    r = _call(db, "PATCH", json={"name": "Renamed"})
    assert r.status_code == 404
    assert r.json()["detail"] == f"Sprint not found: {SPRINT_ID}"
    assert db.commits == 0


@pytest.mark.parametrize(
    "payload, detail",
    [
        ({"end_date": "2026-12-01"}, "End date must be after start date"),  # before the stored start
        ({"start_date": "2026-12-19"}, "End date must be after start date"),  # after the stored end
        ({"start_date": "2026-12-08", "end_date": "2026-12-07"}, "End date must be after start date"),
        ({"end_date": None}, "End date is required"),  # NOT NULL column: a 500 at flush before this
        ({"start_date": None}, "Start date is required"),
    ],
)
def test_patch_refuses_a_window_that_ends_before_it_starts(payload, detail):
    db = _EditSession(_sprint())
    r = _call(db, "PATCH", json=payload)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == detail
    assert (len(db.stmts), db.flushes, db.commits) == (1, 0, 0)  # the lookup, then nothing


def test_patch_accepts_a_window_that_starts_the_day_it_ends():
    db = _EditSession(_sprint())
    r = _call(db, "PATCH", json={"start_date": "2026-12-08", "end_date": "2026-12-08"})
    assert r.status_code == 200, r.text
    assert (r.json()["start_date"], r.json()["end_date"]) == ("2026-12-08", "2026-12-08")
    assert (db.flushes, db.commits) == (1, 1)


@pytest.mark.parametrize(
    "method, path, payload",
    [
        ("PATCH", f"/api/v1/sprints/{SPRINT_ID}", {"name": "   "}),
        ("POST", "/api/v1/sprints", {"name": "   ", "start_date": "2026-12-07"}),
    ],
)
def test_a_whitespace_only_name_is_refused_by_the_schema(method, path, payload):
    db = _Session(_sprint())
    r = _call(db, method, path, json=payload)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["type"] == "string_too_short"  # stripped to "" first
    assert db.stmts == []  # refused before the handler: no lookup, nothing written


# ---- DELETE ----


def test_delete_drops_the_snapshots_unassigns_the_items_then_deletes_the_sprint():
    db = _DeleteSession(_sprint())
    r = _call(db, "DELETE")
    assert r.status_code == 204
    assert r.content == b""
    assert [kind for kind, _ in db.log] == ["execute", "execute", "execute", "delete"]
    assert _sql(db.log[1][1]).startswith(
        "DELETE FROM confidence_snapshots WHERE confidence_snapshots.sprint_id = "
    )
    assert str(SPRINT_ID) in db.log[1][1].compile().params.values()
    # The mixin's onupdate appends updated_at; the UUID literal renders unhyphenated.
    assert _sql(db.log[2][1]).startswith("UPDATE tasks SET sprint_id=NULL,")
    assert str(SPRINT_ID) in db.log[2][1].compile().params.values()
    assert db.commits == 1


def test_delete_unknown_sprint_is_404_and_deletes_nothing():
    db = _DeleteSession(None)  # the lookup raises
    r = _call(db, "DELETE")
    assert r.status_code == 404
    assert r.json()["detail"] == f"Sprint not found: {SPRINT_ID}"
    assert [kind for kind, _ in db.log] == ["execute"]
    assert db.commits == 0


# ---- SprintService.update_sprint ----


async def test_an_explicit_null_clears_the_goal_and_unset_fields_stay():
    sprint = _sprint()
    sprint.goal = "Ship the Storefront"
    sprint.velocity = 8
    db = _Session(sprint)
    db.answers = [_Result(one=sprint)] * 2  # one lookup per update
    svc = SprintService(db)
    await svc.update_sprint(SPRINT_ID, SprintUpdate(goal=None))
    assert sprint.goal is None
    await svc.update_sprint(SPRINT_ID, SprintUpdate(name="Renamed"))
    assert (sprint.name, sprint.goal, sprint.velocity, sprint.status) == (
        "Renamed", None, 8, "active",
    )
    assert (sprint.start_date, sprint.end_date) == (date(2026, 12, 7), date(2026, 12, 18))
