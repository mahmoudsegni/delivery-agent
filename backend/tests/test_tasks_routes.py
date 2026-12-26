"""The Board's task router had no test (issue #180). ``POST`` / ``PATCH /api/v1/tasks``
carried #177's bug twice over: a ``sprint_id`` / ``feature_id`` naming no row was written
and failed the FK at the route's commit as a Postgres 500 (the Create-task modal sends
both from dropdowns, and a sprint deleted on the Sprint page since the Board tab loaded
is still in the list), and ``GET /api/v1/tasks?skip=-1`` was a 500 too (``OFFSET must
not be negative``; ``limit=0`` answered an empty page).

No network, no DB, no broker. The session is ``test_standup_routes._Sess`` plus what
these routes need: ``execute`` also answers ``scalar()`` (the list's count), ``add``
numbers a ``Task`` the way a flush would and applies ``source``'s column default
(``TaskResponse.source: str`` rejects the None a session-less row carries), ``flush``
logs, ``refresh`` stamps ``created_at``, ``delete`` records. The provider push is
recorded on the task object's ``delay`` — ``_enqueue_push`` imports it lazily and finds
the same object. ``_sql`` is ``test_sprint_lifecycle._sql``, ``override`` is
``test_grooming_route.override``.
"""

from datetime import datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.database import get_db
from app.main import app
from app.models.feature import Feature
from app.models.sprint import Sprint
from app.models.task import Task
from app.tasks.tfs_tasks import push_task_to_provider
from test_grooming_route import override
from test_sprint_lifecycle import _sql
from test_standup_routes import SARAH, _member
from test_standup_routes import _Sess as _Base

URL = "/api/v1/tasks"
_ID = "{:08d}-0000-4000-8000-000000000000"  # a valid UUID per row number
SPRINT, FEATURE = _ID.format(11), _ID.format(12)
NOW = datetime(2026, 12, 24, 9)


class _Sess(_Base):
    def __init__(self, reads=(), gets=()):
        super().__init__(reads, gets)
        self.deletes = []

    async def execute(self, stmt):
        res = await super().execute(stmt)
        res.scalar = lambda: 0  # the count query's answer
        return res

    def add(self, obj):
        if isinstance(obj, Task):
            # What a flush does: numbers the row, applies ``source``'s column default.
            obj.id = _ID.format(len(self.adds) + 1)
            obj.source = "local"
        self.adds.append(obj)

    async def flush(self):
        self.log.append("flush")

    async def refresh(self, obj):
        self.log.append("refresh")
        obj.created_at = NOW

    async def delete(self, obj):
        self.deletes.append(obj)


def _call(method, path, *, reads=(), gets=(), json=None):
    session = _Sess(reads, gets)
    app.dependency_overrides[get_db] = override(session)
    try:
        return TestClient(app).request(method, path, json=json), session
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def pushes(monkeypatch):
    """Never a broker: the real ``delay`` would try Redis."""
    calls = []
    monkeypatch.setattr(push_task_to_provider, "delay", lambda *a: calls.append(a))
    return calls


def _task(n, **over):
    # Built without a session: the flush-time defaults TaskResponse validates are set by hand.
    return Task(
        id=_ID.format(n),
        title=f"Storefront task {n}",
        description=None,
        status="todo",
        priority="medium",
        priority_order=0,
        external_id=None,
        source="local",
        created_at=NOW,
        **over,
    )


def _loc(res):
    return res.json()["detail"][0]["loc"][-1]


# ---- GET /tasks ------------------------------------------------------------------


def test_list_defaults_filter_and_page():
    res, session = _call(
        "GET",
        f"{URL}?status=todo&priority=high&skip=10&limit=5",
        reads=[[], [_task(1), _task(2)]],
    )
    assert res.status_code == 200, res.text
    assert res.json()["total"] == 0  # the count's answer, not the page's two rows
    count_sql, page_sql = (_sql(s) for s in session.stmts)
    for sql in (count_sql, page_sql):
        assert "WHERE tasks.status = 'todo' AND tasks.priority = 'high'" in sql
    assert "ORDER BY tasks.created_at DESC LIMIT 5 OFFSET 10" in page_sql
    assert "ORDER BY" not in count_sql


def test_list_assignee_filter_binds_the_uuid_object():
    res, session = _call("GET", f"{URL}?assignee_id={SARAH}", reads=[[], []])
    assert res.status_code == 200, res.text
    # No literal_binds: a UUID object cannot render under it.
    compiled = session.stmts[1].compile(dialect=postgresql.dialect())
    assert "WHERE tasks.assignee_id = " in str(compiled)
    assert compiled.params["assignee_id_1"] == UUID(SARAH)


def test_list_without_filters_has_no_where():
    res, session = _call("GET", URL, reads=[[], []])
    assert res.status_code == 200 and res.json() == {"tasks": [], "total": 0}
    page_sql = _sql(session.stmts[1])
    assert "WHERE" not in page_sql and "LIMIT 50 OFFSET 0" in page_sql


@pytest.mark.parametrize(
    ("query", "literal"),
    [("limit=1", "LIMIT 1"), ("limit=3000", "LIMIT 3000"), ("skip=0", "OFFSET 0")],
)
def test_list_takes_the_edges_the_board_sends(query, literal):
    res, session = _call("GET", f"{URL}?{query}", reads=[[], []])
    assert res.status_code == 200, res.text
    assert literal in _sql(session.stmts[1])


@pytest.mark.parametrize(
    ("query", "key"),
    [("skip=-1", "skip"), ("limit=0", "limit"), ("limit=-5", "limit"), ("skip=junk", "skip")],
)
def test_list_bad_paging_is_422_before_the_session(query, key):
    res, session = _call("GET", f"{URL}?{query}")
    assert res.status_code == 422 and _loc(res) == key
    assert session.stmts == []


def test_summary_counts_by_status_and_priority():
    res, session = _call(
        "GET", f"{URL}/summary", reads=[[("todo", 3), ("done", 5)], [("high", 4), ("low", 4)]]
    )
    assert res.status_code == 200, res.text
    assert res.json() == {
        "total": 8,
        "by_status": [{"status": "todo", "count": 3}, {"status": "done", "count": 5}],
        "by_priority": {"high": 4, "low": 4},
    }
    status_sql, priority_sql = (_sql(s) for s in session.stmts)
    assert "GROUP BY tasks.status" in status_sql
    assert "GROUP BY tasks.priority" in priority_sql


# ---- GET /tasks/{id} -------------------------------------------------------------


def test_detail_404_and_200():
    res, _ = _call("GET", f"{URL}/{_ID.format(1)}")
    assert res.status_code == 404
    assert res.json()["detail"] == f"Task with id {_ID.format(1)} not found"
    res, _ = _call("GET", f"{URL}/{_ID.format(1)}", reads=[[_task(1)]])
    assert res.status_code == 200 and res.json()["id"] == _ID.format(1)


def test_detail_bad_id_is_422():
    res, session = _call("GET", f"{URL}/junk")
    assert res.status_code == 422 and session.stmts == []


# ---- POST /tasks -----------------------------------------------------------------


def test_create_checks_the_assignee_then_the_links_and_pushes(pushes):
    res, session = _call(
        "POST",
        URL,
        json={
            "title": "Ship the checkout",
            "assignee_id": SARAH,
            "sprint_id": SPRINT,
            "feature_id": FEATURE,
        },
        reads=[[_member()]],
        gets=[
            Sprint(id=SPRINT, name="Storefront Sprint 2412"),
            Feature(id=FEATURE, name="Checkout"),
        ],
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert (body["id"], body["assignee_id"], body["sprint_id"], body["feature_id"]) == (
        _ID.format(1),
        SARAH,
        SPRINT,
        FEATURE,
    )
    assert session.lookups == [("Sprint", SPRINT), ("Feature", FEATURE)]
    assert session.log == ["flush", "commit", "refresh"]
    assert pushes == [(_ID.format(1), "create")]


def test_create_without_links_asks_nothing():
    res, session = _call("POST", URL, json={"title": "Ship the checkout"})
    assert res.status_code == 201, res.text
    assert res.json()["sprint_id"] is None and res.json()["feature_id"] is None
    assert session.lookups == [] and session.stmts == []


def test_create_unknown_sprint_is_404_and_writes_nothing(pushes):
    res, session = _call(
        "POST", URL, json={"title": "Ship the checkout", "sprint_id": SPRINT, "feature_id": FEATURE}
    )
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == f"Sprint not found: {SPRINT}"
    assert session.lookups == [("Sprint", SPRINT)]  # the feature is never asked
    assert session.adds == [] and session.log == [] and pushes == []


def test_create_unknown_feature_is_404_and_writes_nothing(pushes):
    res, session = _call(
        "POST",
        URL,
        json={"title": "Ship the checkout", "sprint_id": SPRINT, "feature_id": FEATURE},
        gets=[Sprint(id=SPRINT)],
    )
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == f"Feature not found: {FEATURE}"
    assert session.lookups == [("Sprint", SPRINT), ("Feature", FEATURE)]
    assert session.adds == [] and session.log == [] and pushes == []


def test_create_unknown_assignee_is_still_404():
    res, session = _call(
        "POST",
        URL,
        json={"title": "Ship the checkout", "assignee_id": SARAH, "sprint_id": SPRINT},
    )
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == f"Team member with id {SARAH} not found"
    assert session.lookups == [] and session.adds == []


def test_create_bad_sprint_id_is_422_before_the_session():
    res, session = _call("POST", URL, json={"title": "Ship the checkout", "sprint_id": "junk"})
    assert res.status_code == 422 and _loc(res) == "sprint_id"
    assert session.stmts == [] and session.lookups == []


# ---- PATCH /tasks/{id} -----------------------------------------------------------


def test_update_moves_the_links_and_pushes(pushes):
    res, session = _call(
        "PATCH",
        f"{URL}/{_ID.format(3)}",
        json={"sprint_id": SPRINT, "status": "in_progress"},
        reads=[[_task(3)]],
        gets=[Sprint(id=SPRINT)],
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["sprint_id"], body["status"]) == (SPRINT, "in_progress")
    assert session.lookups == [("Sprint", SPRINT)]
    [event] = session.adds
    assert (event.task_id, event.from_status, event.to_status, event.source) == (
        _ID.format(3),
        "todo",
        "in_progress",
        "api",
    )
    assert pushes == [(_ID.format(3), "update")]


def test_update_unknown_sprint_is_404_and_changes_nothing(pushes):
    task = _task(3)
    res, session = _call(
        "PATCH",
        f"{URL}/{_ID.format(3)}",
        json={"sprint_id": SPRINT, "status": "in_progress"},
        reads=[[task]],
    )
    assert res.status_code == 404, res.text
    assert res.json()["detail"] == f"Sprint not found: {SPRINT}"
    assert task.sprint_id is None and task.status == "todo"  # the setattr loop never ran
    assert session.adds == [] and session.log == [] and pushes == []


def test_update_clearing_the_links_asks_nothing():
    res, session = _call(
        "PATCH",
        f"{URL}/{_ID.format(3)}",
        json={"sprint_id": None, "feature_id": None},
        reads=[[_task(3, sprint_id=SPRINT, feature_id=FEATURE)]],
    )
    assert res.status_code == 200, res.text
    assert res.json()["sprint_id"] is None and res.json()["feature_id"] is None
    assert session.lookups == []


def test_update_same_status_logs_no_event():
    res, session = _call(
        "PATCH", f"{URL}/{_ID.format(3)}", json={"title": "Renamed"}, reads=[[_task(3)]]
    )
    assert res.status_code == 200 and res.json()["title"] == "Renamed"
    assert session.adds == []


# ---- PATCH re-arms a skipped task (#185) -----------------------------------------


@pytest.mark.parametrize(
    "field, value",
    [("description", "Clear now"), ("title", "Renamed"), ("technology", "Go"), ("story_points", 5)],
    ids=["description", "title", "technology", "story_points"],
)
def test_update_rearms_a_skipped_task_when_a_triage_input_changes(pushes, field, value):
    task = _task(3, autopilot_state="skipped")  # _task pins description=None
    task.description = "vague"
    res, _ = _call("PATCH", f"{URL}/{_ID.format(3)}", json={field: value}, reads=[[task]])
    assert res.status_code == 200, res.text
    assert task.autopilot_state is None  # back in _candidates on the next tick


def test_update_keeps_the_skip_when_the_inputs_are_sent_unchanged(pushes):
    task = _task(3, autopilot_state="skipped")
    task.description = "vague"
    res, _ = _call(
        "PATCH",
        f"{URL}/{_ID.format(3)}",
        json={"description": "vague", "status": "in_progress"},  # the drawer re-sends it all
        reads=[[task]],
    )
    assert res.status_code == 200, res.text
    # The status move is not a triage input, and the same text is not a change.
    assert (task.autopilot_state, task.status) == ("skipped", "in_progress")


@pytest.mark.parametrize("state", ["suggested", "dispatched", None])
def test_update_never_touches_the_other_autopilot_states(pushes, state):
    task = _task(3, autopilot_state=state)
    res, _ = _call(
        "PATCH", f"{URL}/{_ID.format(3)}", json={"description": "Clear now"}, reads=[[task]]
    )
    assert res.status_code == 200, res.text
    assert task.autopilot_state == state  # a proposal or a run owns those


# ---- DELETE /tasks/{id} ----------------------------------------------------------


def test_delete_removes_and_404s(pushes):
    task = _task(3)
    res, session = _call("DELETE", f"{URL}/{_ID.format(3)}", reads=[[task]])
    assert res.status_code == 204
    # The commit is get_db's, which the override skips.
    assert session.deletes == [task] and session.log == ["flush"] and pushes == []
    res, _ = _call("DELETE", f"{URL}/{_ID.format(3)}")
    assert res.status_code == 404
