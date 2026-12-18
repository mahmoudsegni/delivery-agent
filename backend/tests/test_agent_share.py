"""The Sprint page's agent share: done items whose agent run merged (issue #140).

No network, no DB: ``_sprint_stats`` runs against a session that captures the
statement, and the compiled SQL is what gets pinned — the EXISTS subquery is
the whole feature (``autopilot_state`` would also count a run that failed).
The second case pins the share's null contract through ``sprint_dashboard``.
The next two pin ``_agent_deliveries`` — the rows behind the share: the join
and its three conjuncts, and the row mapping. The last two pin the AI
Workforce page's global line (#155): the same key over every done item.
"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.schemas.dashboard import AgentDelivery
from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService
from app.services.workforce_stats_service import WorkforceStatsService


class _CaptureSession:
    def __init__(self, row, deliveries=()):
        self._row = row
        self._deliveries = list(deliveries)

    async def execute(self, stmt):
        self.statement = stmt
        # one() for the stats queries, all() for the deliveries query,
        # scalar() for the Workforce rollup's counts
        return SimpleNamespace(
            one=lambda: self._row, all=lambda: self._deliveries, scalar=lambda: 0
        )


def _sql(session):
    """The captured statement as one line of literal-bound Postgres."""
    return " ".join(
        str(
            session.statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).split()
    )


def _row(total, done, agent_done):
    return SimpleNamespace(
        total=total,
        done=done,
        agent_done=agent_done,
        in_progress=0,
        review=0,
        total_points=0,
        done_points=0,
    )


async def test_sprint_stats_counts_done_tasks_with_a_merged_run():
    session = _CaptureSession(_row(6, 4, 2))
    stats = await DashboardService(session)._sprint_stats("sprint-1")
    assert stats["done"] == 4
    assert stats["agent_done"] == 2
    sql = _sql(session)
    # Only done tasks count, and only through a run of theirs that merged.
    assert "FILTER (WHERE tasks.status = 'done' AND (EXISTS (SELECT agent_runs.id" in sql
    assert "agent_runs.task_id = tasks.id" in sql
    assert "agent_runs.status = 'merged'" in sql


@pytest.mark.parametrize(("done", "agent_done", "share"), [(4, 2, 50.0), (8, 0, 0.0), (0, 0, None)])
async def test_share_is_null_until_anything_is_done(monkeypatch, done, agent_done, share):
    # A real zero (0.0: the agent merged none of it) and no measurement (None:
    # nothing is done) are different verdicts — the Kpi renders None as a dash.
    sprint = SimpleNamespace(
        id="sprint-1",
        name="Sprint 1",
        goal=None,
        retrospective_notes=None,
        release_notes=None,
        start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 16),
        status="active",
        stream_id=None,
        capacity_hours=None,
        velocity=None,
    )
    monkeypatch.setattr(DashboardService, "_resolve_sprint", AsyncMock(return_value=sprint))
    monkeypatch.setattr(DashboardService, "_stale_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(DashboardService, "team_load", AsyncMock(return_value=[]))
    monkeypatch.setattr(ConfidenceService, "get_sprint_confidence", AsyncMock(return_value=None))
    session = _CaptureSession(_row(8, done, agent_done))

    dash = await DashboardService(session).sprint_dashboard("sprint-1")

    assert dash is not None
    assert dash.agent_completed_tasks == agent_done
    assert dash.agent_share == share
    assert dash.agent_deliveries == []


async def test_agent_deliveries_are_the_done_items_a_merged_run_delivered():
    session = _CaptureSession(_row(0, 0, 0))
    rows = await DashboardService(session)._agent_deliveries("sprint-1")
    assert rows == []
    sql = _sql(session)
    # The tile's predicate, as rows: done, in this sprint, through a merged run.
    # (The sprint id is a uuid column: literal_binds renders it without hyphens,
    # so the literal itself is not pinned — the conjunct is.)
    assert "JOIN agent_runs ON agent_runs.task_id = tasks.id" in sql
    assert "WHERE tasks.sprint_id = " in sql
    assert "AND tasks.status = 'done' AND agent_runs.status = 'merged' ORDER BY" in sql
    assert "ORDER BY agent_runs.created_at DESC, tasks.title" in sql


async def test_velocity_history_carries_the_share_per_sprint():
    # Newest first, as the query returns them; the response is chronological.
    def row(id, name, status, items_done, agent_done):
        return SimpleNamespace(
            id=id,
            name=name,
            start_date=date(2026, 1, 5),
            status=status,
            velocity=None,
            committed=0,
            completed=0,
            items=0,
            items_done=items_done,
            agent_done=agent_done,
        )

    rows = [
        row("s3", "S3", "active", 0, 0),
        row("s2", "S2", "completed", 4, 0),
        row("s1", "S1", "completed", 4, 2),
    ]
    session = _CaptureSession(_row(0, 0, 0), deliveries=rows)

    resp = await DashboardService(session).velocity_history("stream-1", 8)

    assert [p.name for p in resp.points] == ["S1", "S2", "S3"]
    assert [(p.agent_done, p.agent_share) for p in resp.points] == [(2, 50.0), (0, 0.0), (0, None)]
    sql = _sql(session)
    # The same correlated EXISTS as the tile, as one more counted column.
    assert "count(tasks.id) FILTER (WHERE tasks.status = 'done' AND (EXISTS (SELECT agent_runs.id" in sql
    assert "agent_runs.task_id = tasks.id" in sql
    assert "agent_runs.status = 'merged'" in sql
    assert "GROUP BY sprints.id" in sql


async def test_agent_deliveries_map_a_row():
    row = SimpleNamespace(
        _mapping={
            "task_id": "t1",
            "title": "Saved addresses",
            "external_id": "4113",
            "run_id": "r1",
            "pr_url": "https://x/pr/1",
            "cost_estimate": 0.4,
        }
    )
    rows = await DashboardService(_CaptureSession(_row(0, 0, 0), [row]))._agent_deliveries(
        "sprint-1"
    )
    assert rows == [
        AgentDelivery(
            task_id="t1",
            title="Saved addresses",
            external_id="4113",
            run_id="r1",
            pr_url="https://x/pr/1",
            cost_estimate=0.4,
        )
    ]


async def test_workforce_share_counts_every_done_task_with_a_merged_run():
    session = _CaptureSession((12, 4))

    stats = await WorkforceStatsService(session)._share_of_done()

    # 4 of 12 — the seeded demo's share, rounded.
    assert stats == {"done_tasks": 12, "agent_done_tasks": 4, "share_of_done": 33.3}
    sql = _sql(session)
    # Every done item, no sprint; only through a run of theirs that merged.
    assert "FROM tasks WHERE tasks.status = 'done'" in sql
    assert "count(tasks.id) FILTER (WHERE EXISTS (SELECT agent_runs.id" in sql
    assert "agent_runs.task_id = tasks.id" in sql
    assert "agent_runs.status = 'merged'" in sql
    assert "autopilot_state" not in sql


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ((0, 0), {"done_tasks": 0, "agent_done_tasks": 0, "share_of_done": None}),
        ((3, 0), {"done_tasks": 3, "agent_done_tasks": 0, "share_of_done": 0.0}),
    ],
)
async def test_workforce_share_is_null_until_anything_is_done(row, expected):
    # Done work with none of it by the agent is a real 0.0, not a dash.
    stats = await WorkforceStatsService(_CaptureSession(row))._share_of_done()

    assert stats == expected


async def test_workforce_stats_carry_the_share(monkeypatch):
    share = {"done_tasks": 12, "agent_done_tasks": 4, "share_of_done": 33.3}
    monkeypatch.setattr(WorkforceStatsService, "_share_of_done", AsyncMock(return_value=share))

    stats = await WorkforceStatsService(_CaptureSession([])).get_stats()

    assert {k: stats[k] for k in share} == share
    assert stats["total_runs"] == 0
