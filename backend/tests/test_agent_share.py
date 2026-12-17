"""The Sprint page's agent share: done items whose agent run merged (issue #140).

No network, no DB: ``_sprint_stats`` runs against a session that captures the
statement, and the compiled SQL is what gets pinned — the EXISTS subquery is
the whole feature (``autopilot_state`` would also count a run that failed).
The second case pins the share's null contract through ``sprint_dashboard``.
"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService


class _CaptureSession:
    def __init__(self, row):
        self._row = row

    async def execute(self, stmt):
        self.statement = stmt
        return SimpleNamespace(one=lambda: self._row)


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
    sql = " ".join(
        str(
            session.statement.compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        ).split()
    )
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
