"""The sprints router's read side had no test (issue #199): ``GET /api/v1/sprints``
(the Sprint page's list), ``/active``, ``/{id}``, ``GET|POST|DELETE /{id}/tasks``,
``/forecast`` and ``/burndown`` were exercised by nothing — and writing the test
found two holes. ``get_sprint_tasks`` names its query param ``status``, which
shadows ``fastapi.status`` inside the function, so its own 404 branch was a 500 on
master; and the list's ``skip`` / ``limit`` were unbounded (``?limit=-1`` →
``LIMIT must not be negative``, ``?limit=0`` → an empty page).

No network, no DB. The session is ``test_standup_routes._Sess`` plus what these
routes need: ``execute`` also answers ``one()`` (the stats aggregate), the SESSION
answers ``scalar(stmt)`` (the list's count goes through ``AsyncSession.scalar``),
``flush`` logs. ``SprintService`` stays real for the list, the lookup, the stats
and the task moves; ``get_burndown`` is a class-level recorder and ``forecast`` —
imported by name into the router — is patched ON THE ROUTER MODULE. ``_sprint`` /
``_sql`` are ``test_sprint_lifecycle``'s, ``_task`` is ``test_tasks_routes``'.
"""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import sprints as sprints_api
from app.database import get_db
from app.main import app
from app.schemas.sprint import SprintBurndown, SprintWithStats
from app.services.sprint_service import SprintNotFoundError, SprintService
from test_grooming_route import override
from test_sprint_lifecycle import SPRINT_ID, _sprint, _sql
from test_standup_routes import _Rec, _nh
from test_standup_routes import _Sess as _Base
from test_tasks_routes import _ID, _task

URL = "/api/v1/sprints"
TASKS = f"{URL}/{SPRINT_ID}/tasks"
NOT_FOUND = f"Sprint not found: {SPRINT_ID}"
NH = _nh(str(SPRINT_ID))


class _Sess(_Base):
    async def execute(self, stmt):
        res = await super().execute(stmt)
        res.one = res.scalar_one_or_none  # the stats aggregate
        return res

    async def scalar(self, stmt):
        return (await self.execute(stmt)).scalar_one_or_none()

    async def flush(self):
        self.log.append("flush")


def _call(monkeypatch, method, path, *, reads=(), json=None, patches=()):
    session = _Sess(reads)
    for owner, name, rec in patches:
        monkeypatch.setattr(owner, name, rec)
    app.dependency_overrides[get_db] = override(session)
    try:
        return TestClient(app).request(method, path, json=json), session
    finally:
        app.dependency_overrides.clear()


# ---- GET /sprints ----------------------------------------------------------------


def test_list_filters_counts_then_pages(monkeypatch):
    res, session = _call(
        monkeypatch, "GET", f"{URL}?status=active&skip=10&limit=5", reads=[[9], [_sprint()]]
    )
    assert res.status_code == 200, res.text
    assert res.json()["total"] == 9  # the count's answer, not the page's one row
    count_sql, page_sql = (_sql(s) for s in session.stmts)
    for sql in (count_sql, page_sql):
        assert "WHERE sprints.status = 'active'" in sql  # the count wraps the filter
    assert "ORDER BY sprints.start_date DESC LIMIT 5 OFFSET 10" in page_sql
    assert "ORDER BY" not in count_sql


def test_list_without_a_status_has_no_where(monkeypatch):
    res, session = _call(monkeypatch, "GET", URL, reads=[[2], [_sprint("planning")]])
    assert res.status_code == 200, res.text
    assert res.json()["total"] == 2
    assert "WHERE" not in _sql(session.stmts[0]) and "WHERE" not in _sql(session.stmts[1])
    assert "LIMIT 50 OFFSET 0" in _sql(session.stmts[1])


@pytest.mark.parametrize("query, sql", [("skip=0", "OFFSET 0"), ("limit=1", "LIMIT 1")])
def test_list_takes_the_edges(monkeypatch, query, sql):
    res, session = _call(monkeypatch, "GET", f"{URL}?{query}", reads=[[0], []])
    assert res.status_code == 200, res.text
    assert sql in _sql(session.stmts[1])


@pytest.mark.parametrize(
    "query, key", [("skip=-1", "skip"), ("limit=0", "limit"), ("limit=-5", "limit")]
)
def test_list_bad_paging_is_422_before_the_session(monkeypatch, query, key):
    """Master: ``?limit=-1`` / ``?skip=-1`` were Postgres 500s, ``?limit=0`` a 200."""
    res, session = _call(monkeypatch, "GET", f"{URL}?{query}")
    assert res.status_code == 422, res.text
    assert res.json()["detail"][0]["loc"][-1] == key
    assert session.stmts == []


# ---- GET /sprints/active ---------------------------------------------------------


def test_active_sprint_is_null_when_none_runs(monkeypatch):
    res, session = _call(monkeypatch, "GET", f"{URL}/active")
    assert res.status_code == 200 and res.json() is None
    sql = _sql(session.stmts[0])
    assert "WHERE sprints.status = 'active'" in sql
    assert "ORDER BY sprints.start_date DESC, sprints.end_date DESC LIMIT 1" in sql
    assert len(session.stmts) == 1


def test_active_sprint_comes_with_its_stats(monkeypatch):
    sprint = _sprint()
    stats = SprintWithStats.model_validate(sprint).model_copy(update={"total_tasks": 3})
    rec = _Rec(stats)
    res, session = _call(
        monkeypatch,
        "GET",
        f"{URL}/active",
        reads=[[sprint]],
        patches=[(SprintService, "get_sprint_with_stats", rec)],
    )
    assert res.status_code == 200, res.text
    assert res.json()["total_tasks"] == 3
    assert rec.calls == [((SPRINT_ID,), {})]  # the UUID object off the row
    assert len(session.stmts) == 1


# ---- GET /sprints/{id} -----------------------------------------------------------


def test_get_sprint_carries_the_aggregate(monkeypatch):
    agg = SimpleNamespace(total=4, completed=1, total_points=8, completed_points=2)
    res, session = _call(monkeypatch, "GET", f"{URL}/{SPRINT_ID}", reads=[[_sprint()], [agg]])
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["total_tasks"], body["completed_tasks"]) == (4, 1)
    assert (body["total_story_points"], body["completed_story_points"]) == (8, 2)
    assert body["progress_percentage"] == 25.0
    assert f"sprints.id = '{NH}'" in _sql(session.stmts[0])
    assert f"tasks.sprint_id = '{NH}'" in _sql(session.stmts[1])


def test_get_unknown_sprint_is_404(monkeypatch):
    res, session = _call(monkeypatch, "GET", f"{URL}/{SPRINT_ID}")
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
    assert len(session.stmts) == 1  # the lookup only


def test_bad_sprint_id_is_422_before_the_session(monkeypatch):
    res, session = _call(monkeypatch, "GET", f"{URL}/not-a-uuid")
    assert res.status_code == 422
    assert session.stmts == []


# ---- GET /sprints/{id}/tasks -----------------------------------------------------


def test_sprint_tasks_are_ordered_by_priority(monkeypatch):
    tasks = [_task(1, sprint_id=str(SPRINT_ID)), _task(2, sprint_id=str(SPRINT_ID))]
    res, session = _call(monkeypatch, "GET", f"{TASKS}?status=todo", reads=[[_sprint()], tasks])
    assert res.status_code == 200, res.text
    assert res.json()["total"] == 2
    sql = _sql(session.stmts[1])
    assert f"tasks.sprint_id = '{NH}'" in sql
    assert "tasks.status = 'todo'" in sql
    assert "ORDER BY tasks.priority_order" in sql


def test_sprint_tasks_of_an_unknown_sprint_is_404(monkeypatch):
    """Master: the ``status`` query param shadowed ``fastapi.status`` here — a 500."""
    res, session = _call(monkeypatch, "GET", TASKS)
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == NOT_FOUND
    assert len(session.stmts) == 1  # the lookup only


# ---- POST|DELETE /sprints/{id}/tasks ---------------------------------------------


def test_add_tasks_moves_them_and_commits(monkeypatch):
    task = _task(1)
    ids = [_ID.format(1), _ID.format(2)]
    res, session = _call(
        monkeypatch, "POST", TASKS, json={"task_ids": ids}, reads=[[_sprint()], [task]]
    )
    assert res.status_code == 200, res.text
    assert res.json()["total"] == 1  # the one that exists, not the two asked for
    assert res.json()["tasks"][0]["sprint_id"] == str(SPRINT_ID)
    assert session.log == ["flush", "commit"]
    assert f"tasks.id IN ('{_nh(ids[0])}', '{_nh(ids[1])}')" in _sql(session.stmts[1])


def test_add_tasks_to_an_unknown_sprint_is_404_and_commits_nothing(monkeypatch):
    res, session = _call(monkeypatch, "POST", TASKS, json={"task_ids": [_ID.format(1)]}, reads=[[]])
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
    assert len(session.stmts) == 1 and session.log == []


def test_remove_tasks_from_an_unknown_sprint_is_404(monkeypatch):
    res, session = _call(
        monkeypatch, "DELETE", TASKS, json={"task_ids": [_ID.format(1)]}, reads=[[]]
    )
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
    assert len(session.stmts) == 1 and session.log == []


def test_remove_tasks_is_scoped_to_this_sprint(monkeypatch):
    task = _task(1, sprint_id=str(SPRINT_ID))
    res, session = _call(
        monkeypatch,
        "DELETE",
        TASKS,
        json={"task_ids": [_ID.format(1)]},
        reads=[[_sprint()], [task]],
    )
    assert res.status_code == 200, res.text
    assert res.json()["tasks"][0]["sprint_id"] is None
    assert session.log == ["flush", "commit"]
    # The second conjunct is what keeps a /tasks removal from unassigning another
    # sprint's item.
    assert f"tasks.sprint_id = '{NH}'" in _sql(session.stmts[1])


def test_a_task_id_that_is_not_a_uuid_is_422(monkeypatch):
    res, session = _call(monkeypatch, "POST", TASKS, json={"task_ids": ["junk"]})
    assert res.status_code == 422
    assert session.stmts == []


# ---- GET /sprints/{id}/forecast|burndown -----------------------------------------


def test_forecast_passes_the_session_and_the_uuid(monkeypatch):
    rec = _Rec({"p50_days": 3})
    res, session = _call(
        monkeypatch,
        "GET",
        f"{URL}/{SPRINT_ID}/forecast",
        patches=[(sprints_api, "forecast", rec)],
    )
    assert res.status_code == 200 and res.json() == {"p50_days": 3}
    assert rec.calls == [((session, SPRINT_ID), {})]
    assert session.stmts == []


def test_forecast_of_an_unknown_sprint_is_404(monkeypatch):
    rec = _Rec(raise_=SprintNotFoundError("nope"))
    res, _ = _call(
        monkeypatch,
        "GET",
        f"{URL}/{SPRINT_ID}/forecast",
        patches=[(sprints_api, "forecast", rec)],
    )
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND


def test_burndown_round_trips(monkeypatch):
    series = SprintBurndown(
        sprint_id=SPRINT_ID, sprint_name="Storefront Sprint 2404", total_points=10, data_points=[]
    )
    rec = _Rec(series)
    res, session = _call(
        monkeypatch,
        "GET",
        f"{URL}/{SPRINT_ID}/burndown",
        patches=[(SprintService, "get_burndown", rec)],
    )
    assert res.status_code == 200, res.text
    assert res.json() == {
        "sprint_id": str(SPRINT_ID),
        "sprint_name": "Storefront Sprint 2404",
        "total_points": 10,
        "unit": "pts",
        "data_points": [],
    }
    assert rec.calls == [((SPRINT_ID,), {})]
    assert session.stmts == []


def test_burndown_of_an_unknown_sprint_is_404(monkeypatch):
    rec = _Rec(raise_=SprintNotFoundError("nope"))
    res, _ = _call(
        monkeypatch,
        "GET",
        f"{URL}/{SPRINT_ID}/burndown",
        patches=[(SprintService, "get_burndown", rec)],
    )
    assert res.status_code == 404 and res.json()["detail"] == NOT_FOUND
