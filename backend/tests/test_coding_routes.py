"""The /coding/* routes — dispatch, repositories, stats, runs, events, merge, revise (issue #162).

No network, no DB, no production change. A queue-backed session answers the
selects in order and records statements / adds / commits behind
``dependency_overrides[get_db]``; the three Celery tasks are replaced ON THE
ROUTE MODULE (the routes look the names up as module globals at call time, so
a fake session never meets a broker); the two services the routes front are
patched at the class. #158 pinned the service these routes wrap — this pins
what the routes themselves add, which is thin but load-bearing; #168 types the
five keys ``UUID`` so a non-UUID is a 422 before any handler runs.
"""

from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.v1 import coding
from app.config import settings
from app.database import get_db
from app.integrations.coding_agent import CodingAgentError
from app.integrations.task_provider import ReadOnlyProviderError
from app.main import app
from app.models.agent_run import AgentRun
from app.models.agent_run_event import AgentRunEvent
from app.services.repo_service import RepoService
from app.services.workforce_stats_service import WorkforceStatsService
from test_sprint_lifecycle import _sql


class _Result:
    def __init__(self, one=None, rows=()):
        self._one, self._rows = one, list(rows)

    def scalar_one_or_none(self):
        return self._one

    def scalars(self):  # returns itself so .all() chains the way the routes do
        return self

    def all(self):
        return self._rows


class _Session:
    """Answers the queued results in order; records statements, adds, commits."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.stmts, self.added, self.commits = [], [], 0

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return self.answers.pop(0)

    def add(self, obj):
        obj.id = obj.id or str(uuid4())  # the mixin's id default, applied by the real flush
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1


# Real UUID shapes: four of the paths are validated (issue #168)
RUN = "11111111-1111-4111-8111-111111111111"
TASK = "22222222-2222-4222-8222-222222222222"


def _run(status="pr_open", **over):
    # Built without a session: id / created_at are flush-time defaults and the
    # Python-side ones (status, iteration, cost_estimate) only apply at flush —
    # AgentRunResponse validates all of them, so they are set by hand.
    fields = dict(
        id=RUN,
        task_id=TASK,
        status=status,
        iteration=0,
        cost_estimate=0.0,
        created_at=datetime(2026, 12, 20),
    )
    return AgentRun(**{**fields, **over})


@pytest.fixture
def queued(monkeypatch):
    """Replaces the three Celery tasks on the route module; returns the call log."""
    calls = []
    for name in ("dispatch_coding_agent", "merge_coding_run", "revise_coding_run"):
        monkeypatch.setattr(
            coding, name, SimpleNamespace(delay=lambda *a, _n=name: calls.append((_n, *a)))
        )
    return calls


def _call(db, method, path, **kw):
    async def _override():
        yield db

    app.dependency_overrides[get_db] = _override
    try:
        return TestClient(app).request(method, f"/api/v1/coding{path}", **kw)
    finally:
        app.dependency_overrides.clear()


# ---- dispatch ----


def test_dispatch_returns_an_in_flight_run_untouched(queued):
    db = _Session(_Result(one=_run("running")))
    r = _call(db, "POST", "/dispatch", json={"task_id": TASK})
    assert (r.status_code, r.json()) == (202, {"run_id": RUN, "status": "running"})
    # A UUID(as_uuid=False) value renders without hyphens under literal_binds
    assert "agent_runs.task_id = '22222222222242228222222222222222'" in _sql(db.stmts[0])
    assert (len(db.stmts), db.added, db.commits, queued) == (1, [], 0, [])


@pytest.mark.parametrize("status", ["failed", "ci_failed"])
def test_dispatch_retries_a_dead_run_in_place(status, queued):
    run = _run(status, error="CI red")
    db = _Session(_Result(one=run), _Result(one=run))  # the route's lookup, then create_run's
    r = _call(db, "POST", "/dispatch", json={"task_id": TASK})
    assert (r.status_code, r.json()) == (202, {"run_id": RUN, "status": "dispatched"})
    assert (run.status, run.error) == ("dispatched", None)
    assert (len(db.stmts), db.commits) == (2, 1)
    assert queued == [("dispatch_coding_agent", RUN)]


def test_dispatch_creates_and_queues_a_new_run(queued):
    db = _Session(_Result(), _Result())
    r = _call(db, "POST", "/dispatch", json={"task_id": TASK, "repository": "cdn"})
    assert r.status_code == 202, r.text
    (added,) = db.added
    assert (added.task_id, added.repository, added.status) == (TASK, "cdn", "dispatched")
    assert (r.json()["run_id"], queued) == (added.id, [("dispatch_coding_agent", added.id)])


# ---- repositories ----


def test_repositories_merge_known_used_and_remote_without_duplicates(monkeypatch):
    monkeypatch.setattr(settings, "coding_agent_known_repos", "known, used")

    async def remote(self):
        return ["ado-repo"]

    monkeypatch.setattr(RepoService, "list_ado_repositories", remote)
    db = _Session(_Result(rows=[("used",), ("known",), ("ado-repo",)]))
    r = _call(db, "GET", "/repositories")
    assert (r.status_code, r.json()) == (200, {"repositories": ["known", "used", "ado-repo"]})
    assert "agent_runs.repository IS NOT NULL" in _sql(db.stmts[0])


@pytest.mark.parametrize(
    ("exc", "code", "detail"),
    [
        (ReadOnlyProviderError("read-only provider"), 403, "read-only provider"),
        (CodingAgentError("bad repo"), 400, "bad repo"),
        (
            httpx.ConnectError("connection refused"),
            502,
            "Azure DevOps unreachable: connection refused",
        ),
    ],
)
def test_create_repository_maps_each_failure_to_its_status(exc, code, detail, monkeypatch):
    async def failing(self, *args, **kw):
        raise exc

    monkeypatch.setattr(RepoService, "create_and_seed", failing)
    r = _call(_Session(), "POST", "/repositories", json={"name": "cdn"})
    assert (r.status_code, r.json()) == (code, {"detail": detail})


def test_create_repository_passes_the_flags_through_and_rejects_a_bad_name(monkeypatch):
    seen = []

    async def create(self, name, seed, force_seed):
        seen.append((name, seed, force_seed))
        return {"name": name, "seeded": seed}

    monkeypatch.setattr(RepoService, "create_and_seed", create)
    r = _call(_Session(), "POST", "/repositories", json={"name": "cdn", "force_seed": True})
    assert r.status_code == 201, r.text
    assert (r.json(), seen) == ({"name": "cdn", "seeded": True}, [("cdn", True, True)])
    r = _call(_Session(), "POST", "/repositories", json={"name": "bad name!"})
    assert (r.status_code, seen) == (422, [("cdn", True, True)])  # refused before the service


# ---- stats ----


def test_stats_pass_the_workforce_dict_through(monkeypatch):
    stats = {"runs_total": 6, "runs_by_status": {"merged": 4}}

    async def get(self):
        return stats

    monkeypatch.setattr(WorkforceStatsService, "get_stats", get)
    db = _Session()
    r = _call(db, "GET", "/stats")
    assert (r.status_code, r.json(), db.stmts) == (200, stats, [])


# ---- runs ----


def test_list_runs_filters_by_status_newest_first_and_hides_the_result():
    run = _run("merged", result={"diff": "x"}, spec={"summary": "s"})

    def first_sql(query):
        db = _Session(_Result(rows=[run]))
        r = _call(db, "GET", f"/runs{query}")
        assert r.status_code == 200, r.text
        assert [row["id"] for row in r.json()] == [RUN]
        return db, r

    db, r = first_sql("?status_filter=merged")
    assert "result" not in r.json()[0] and "spec" not in r.json()[0]  # the AgentRunResponse shape
    sql = _sql(db.stmts[0])
    assert "WHERE agent_runs.status = 'merged'" in sql
    assert "ORDER BY agent_runs.created_at DESC" in sql
    db, _ = first_sql("?status=merged")
    assert "WHERE" not in _sql(db.stmts[0])  # the Python parameter name is the one that filters


def test_run_for_task_is_the_run_or_json_null():
    db = _Session(_Result(one=_run()))
    r = _call(db, "GET", f"/runs/{TASK}")
    assert (r.status_code, r.json()["id"]) == (200, RUN)
    assert "agent_runs.task_id = '22222222222242228222222222222222'" in _sql(db.stmts[0])
    r = _call(_Session(_Result()), "GET", f"/runs/{TASK}")
    assert (r.status_code, r.json()) == (200, None)


@pytest.mark.parametrize(
    ("method", "path", "kw", "key"),
    [
        ("GET", "/runs/not-a-uuid", {}, "task_id"),
        ("GET", "/runs/run-1/events", {}, "run_id"),
        ("POST", "/runs/run-1/merge", {}, "run_id"),
        ("POST", "/runs/run-1/revise", {"json": {"comment": "Add tests"}}, "run_id"),
        ("POST", "/dispatch", {"json": {"task_id": "not-a-uuid"}}, "task_id"),
    ],
)
def test_a_non_uuid_key_is_a_422_before_the_handler(method, path, kw, key, queued):
    db = _Session()
    r = _call(db, method, path, **kw)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"][-1] == key
    assert (db.stmts, queued, db.answers) == ([], [], [])  # no session, no Celery


# ---- events ----


def test_events_come_after_the_cursor_with_the_run_status():
    events = [
        AgentRunEvent(seq=4, kind="turn", message="Compiled", payload={"files": 2}),
        AgentRunEvent(seq=5, kind="pr", message="PR opened", payload=None),
    ]
    db = _Session(_Result(one=_run("pr_open")), _Result(rows=events))
    r = _call(db, "GET", f"/runs/{RUN}/events?after_seq=3")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run_status"] == "pr_open"
    assert [(e["seq"], e["kind"], e["message"]) for e in body["events"]] == [
        (4, "turn", "Compiled"),
        (5, "pr", "PR opened"),
    ]
    sql = _sql(db.stmts[1])
    # A UUID(as_uuid=False) column renders without hyphens under literal_binds, so
    # the run conjunct is pinned by name.
    assert "agent_run_events.run_id = " in sql
    assert "agent_run_events.seq > 3" in sql
    assert sql.endswith("ORDER BY agent_run_events.seq")


# ---- 404 / merge / revise ----


@pytest.mark.parametrize(
    ("method", "path", "kw"),
    [
        ("POST", f"/runs/{RUN}/merge", {}),
        ("POST", f"/runs/{RUN}/revise", {"json": {"comment": "Add tests"}}),
        ("GET", f"/runs/{RUN}/events", {}),
    ],
)
def test_unknown_run_is_404_before_any_second_query(method, path, kw, queued):
    db = _Session(_Result())
    r = _call(db, method, path, **kw)
    assert (r.status_code, r.json(), len(db.stmts), queued) == (
        404,
        {"detail": "Run not found"},
        1,
        [],
    )


def test_merge_queues_a_pr_open_run(queued):
    db = _Session(_Result(one=_run("pr_open")))
    r = _call(db, "POST", f"/runs/{RUN}/merge")
    assert "agent_runs.id = " in _sql(db.stmts[0])  # the lookup is by run id
    assert (r.status_code, r.json(), queued) == (
        202,
        {"run_id": RUN, "status": "merging"},
        [("merge_coding_run", RUN)],
    )


@pytest.mark.parametrize("status", ["dispatched", "running", "ci_pending", "merged", "failed"])
def test_merge_refuses_every_other_status_without_queueing(status, queued):
    db = _Session(_Result(one=_run(status)))
    r = _call(db, "POST", f"/runs/{RUN}/merge")
    assert (r.status_code, r.json(), queued) == (
        400,
        {"detail": f"Run is not mergeable in status '{status}'."},
        [],
    )


def test_revise_queues_with_the_comment_after_the_404_check(queued):
    db = _Session(_Result(one=_run("pr_open")))
    r = _call(db, "POST", f"/runs/{RUN}/revise", json={"comment": "Add tests"})
    assert (r.status_code, r.json(), queued, len(db.stmts)) == (
        202,
        {"run_id": RUN, "status": "revising"},
        [("revise_coding_run", RUN, "Add tests")],
        1,  # no status gate at the route: the task re-loads and refuses
    )
    db = _Session()
    r = _call(db, "POST", f"/runs/{RUN}/revise", json={"comment": ""})
    assert (r.status_code, db.stmts) == (422, [])  # min_length, before the handler runs
