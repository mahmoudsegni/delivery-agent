"""Every remaining date-valued "today" reads the team's calendar day (issue #179).

``BEAT_TIMEZONE`` names the day a dated record means (``config.team_today``).
#132 gave the brief, the snapshot and the scheduled round that day; #178 the
tracker sync's sprint dating. The READERS were left on the container's UTC
date, so at 08:00 in Tokyo each still answered yesterday's question — the
burndown's live dot sat on yesterday's slot while the sync had already dated
the sprint on today.

Thirteen sites in seven modules, each pinned. No network, no DB: ``team_today``
is replaced ON EACH MODULE (``raising=False``, so the name exists wherever it
is read), the session is a queue of one row list per ``execute`` that keeps
every statement, and a bound date is pinned by its compiled literal-bound SQL.

Left on the UTC clock on purpose: instants (``_utcnow()``, ``*_at`` stamps), the
LLM budget's day (``llm_tasks.py``, the author's ``ponytail:`` ceiling) and the
seed's "today".

#182 moves the Flow page's day buckets (``flow_metrics``) onto the same day: a
Tokyo team's 08:00 done sat in yesterday's throughput column. Its three readers
take the instant, so the patched reader answers ``TEAM_DAY`` for "today" and the
real team day for any other instant.

#183 gives the analyses' ``as_of`` day the same rule: ``detect_blockers_data``,
``plan_sprint`` and ``assess_release`` judged sprint boundaries on the UTC
calendar day of a data-freshness instant while the sprint dates they compared
against were team-calendar dates.
"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.config import settings, team_today as real_team_today
from app.services import (
    agent_analysis_service,
    burndown_service,
    confidence_service,
    dashboard_service,
)
from app.services import forecast_service, sprint_service, workforce_stats_service
from app.services.agent_analysis_service import AgentAnalysisService
from app.services.burndown_service import BurndownService
from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService
from app.services.sprint_service import SprintService
from app.services.workforce_stats_service import WorkforceStatsService
from app.tasks import sprint_tasks
from test_agent_share import _row
from test_sprint_lifecycle import SPRINT_ID, _sql
from test_sprint_risk import _member, _run, _sprint

TEAM_DAY = date(2031, 1, 10)  # a Friday no box will reach
NOON = datetime(2031, 1, 10, 12, 0, tzinfo=timezone.utc)
EVENING_UTC = datetime(2031, 1, 4, 15, 30, tzinfo=timezone.utc)  # the 5th in Tokyo
READERS = (agent_analysis_service, burndown_service, forecast_service, sprint_service,
           sprint_tasks, dashboard_service, confidence_service, workforce_stats_service)


def _team_day(now=None):
    """The patched reader: today is TEAM_DAY, any other instant its real team day."""
    return TEAM_DAY if now is None else real_team_today(now)


@pytest.fixture(autouse=True)
def _teams_day(monkeypatch):
    for module in READERS:
        monkeypatch.setattr(module, "team_today", _team_day, raising=False)


class _Rows(list):
    """One execute's answer: iterable, and whatever the caller asks of it."""

    def all(self):
        return list(self)

    def scalars(self):
        return self

    def one(self):
        return self[0]

    def scalar(self):
        return self[0] if self else None

    def scalar_one(self):
        return self[0]

    def scalar_one_or_none(self):
        return self[0] if self else None


class _Cap:
    """Answers each execute with the next seeded row list; keeps every statement."""

    def __init__(self, *answers):
        self.answers = [_Rows(a) for a in answers]
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        assert self.answers, f"unexpected extra query: {stmt}"
        return self.answers.pop(0)


def _window(**over):
    """A nine-day sprint with the team's day in the middle."""
    return SimpleNamespace(**{
        "id": SPRINT_ID, "name": "Storefront Sprint 2404",
        "start_date": TEAM_DAY - timedelta(days=4),
        "end_date": TEAM_DAY + timedelta(days=4),
    } | over)


# --- burndown ---------------------------------------------------------------


async def test_burndown_live_point_lands_on_the_team_day(monkeypatch):
    monkeypatch.setattr(SprintService, "get_sprint", AsyncMock(return_value=_window()))
    monkeypatch.setattr(SprintService, "get_today_burndown_point",
                        AsyncMock(return_value=(5.0, 8.0)))
    monkeypatch.setattr(SprintService, "work_units",
                        AsyncMock(return_value=(10, 2, "points")))
    monkeypatch.setattr(BurndownService, "_snapshot_readings", AsyncMock(return_value={}))

    series = await BurndownService(None).get_series(SPRINT_ID)

    live = [(p.date, p.remaining_points) for p in series.data_points if p.source == "live"]
    assert len(series.data_points) == 9 and live == [(TEAM_DAY, 8)]


async def test_todays_ideal_point_is_the_team_days(monkeypatch):
    monkeypatch.setattr(SprintService, "get_sprint", AsyncMock(return_value=_window()))
    monkeypatch.setattr(SprintService, "work_units",
                        AsyncMock(return_value=(10, 2, "points")))

    ideal, actual = await SprintService(None).get_today_burndown_point(SPRINT_ID)

    # Day 4 of 8: half the plan spent. On the UTC clock the date precedes the
    # window and the clamp answers the whole plan.
    assert (ideal, actual) == (5.0, 8.0)


# --- forecast / risk alert ----------------------------------------------------


async def test_weekly_throughput_window_opens_on_the_teams_monday(monkeypatch):
    monkeypatch.setattr(settings, "beat_timezone", "Asia/Tokyo")
    cap = _Cap([])

    await forecast_service.weekly_throughput(cap, weeks=3)

    monday = datetime(2030, 12, 23, tzinfo=ZoneInfo("Asia/Tokyo"))
    assert f") - {monday.timestamp()}) / " in _sql(cap.statements[0])


async def test_forecast_budget_counts_from_the_team_day(monkeypatch):
    monkeypatch.setattr(SprintService, "get_sprint",
                        AsyncMock(return_value=_window(end_date=TEAM_DAY + timedelta(days=3))))
    monkeypatch.setattr(SprintService, "work_units", AsyncMock(return_value=(6, 0, "items")))
    monkeypatch.setattr(forecast_service, "weekly_throughput", AsyncMock(return_value=[5, 5, 5]))

    payload = await forecast_service.forecast(None, SPRINT_ID)

    # 6 items at 5 a week is two weeks; three days of budget is not enough.
    assert (payload["p50_days"], payload["on_time_probability"]) == (14, 0.0)


async def test_risk_alert_counts_days_left_from_the_team_day(monkeypatch):
    sprint = _sprint()
    sprint.end_date = TEAM_DAY + timedelta(days=2)

    _, sent, _ = await _run(monkeypatch, sprint=sprint, members=[_member("Sarah Chen", "42")],
                            payload={"on_time_probability": 0.3, "p50_days": 14})

    assert "p50 14d vs 2d left" in sent[0][1]


# --- dashboard ---------------------------------------------------------------


async def test_sprint_dashboard_days_remaining_from_the_team_day(monkeypatch):
    sprint = _window(id="sprint-1", name="Sprint 1", goal=None, retrospective_notes=None,
                     release_notes=None, start_date=TEAM_DAY - timedelta(days=11),
                     end_date=TEAM_DAY + timedelta(days=3), status="active",
                     stream_id=None, capacity_hours=None, velocity=None)
    monkeypatch.setattr(DashboardService, "_resolve_sprint", AsyncMock(return_value=sprint))
    monkeypatch.setattr(DashboardService, "_stale_tasks", AsyncMock(return_value=[]))
    monkeypatch.setattr(DashboardService, "team_load", AsyncMock(return_value=[]))
    monkeypatch.setattr(ConfidenceService, "get_sprint_confidence", AsyncMock(return_value=None))
    cap = _Cap([_row(8, 4, 2)], [])

    dash = await DashboardService(cap).sprint_dashboard("sprint-1")

    assert dash is not None and dash.days_remaining == 3


async def test_investment_trend_closes_sprints_on_the_team_day(monkeypatch):
    monkeypatch.setattr(DashboardService, "_resolve_sprint", AsyncMock(return_value=None))
    cap = _Cap([])

    trend = await DashboardService(cap).investment_trend(4)

    assert trend.sprints == []
    assert "sprints.end_date < '2031-01-10'" in _sql(cap.statements[0])


async def test_flow_cfd_ends_on_the_team_day(monkeypatch):
    monkeypatch.setattr(dashboard_service, "_utcnow", lambda: NOON)
    done_event = ("t1", "done", NOON, "sync", "Saved addresses", NOON - timedelta(days=2))
    cap = _Cap([], [0], [], [done_event], [])

    flow = await DashboardService(cap).flow_metrics(days=30)

    assert (flow.cfd[0].date, flow.cfd[-1].date, flow.cfd[-1].done) == (
        date(2030, 12, 11), TEAM_DAY, 1,
    )


def _tokyo_flow(monkeypatch, *answers, now=NOON):
    """A session under a Tokyo clock: `_utcnow` is `now`, today is its team day."""
    monkeypatch.setattr(settings, "beat_timezone", "Asia/Tokyo")
    monkeypatch.setattr(dashboard_service, "_utcnow", lambda: now)
    monkeypatch.setattr(
        dashboard_service, "team_today", lambda instant=None: real_team_today(instant or now)
    )
    return _Cap(*answers)


async def test_flow_throughput_buckets_on_the_team_day(monkeypatch):
    cap = _tokyo_flow(monkeypatch, [], [0], [(date(2031, 1, 5), 1)], [], [])

    flow = await DashboardService(cap).flow_metrics(days=30)

    day = "date(timezone('Asia/Tokyo', task_status_events.changed_at))"
    sql = _sql(cap.statements[2])
    assert sql.startswith(f"SELECT {day} AS day,") and sql.count(day) == 2  # SELECT, GROUP BY
    assert [(b.date, b.count) for b in flow.throughput] == [(date(2031, 1, 5), 1)]


async def test_flow_completed_on_is_the_team_day(monkeypatch):
    earlier = EVENING_UTC - timedelta(days=1)
    events = [
        ("t1", "in_progress", earlier, "sync", "Saved addresses", None),
        ("t1", "done", EVENING_UTC, "sync", "Saved addresses", None),
    ]
    cap = _tokyo_flow(monkeypatch, [], [2], [], events, [])

    flow = await DashboardService(cap).flow_metrics(days=30)

    assert [(i.task_id, i.completed_on) for i in flow.items] == [("t1", date(2031, 1, 5))]


async def test_flow_cfd_dates_events_and_the_window_edge_on_the_team_day(monkeypatch):
    # 03:00 on the 11th in Tokyo: the 30-day window opens on the 12th there.
    now = datetime(2031, 1, 10, 18, 0, tzinfo=timezone.utc)
    in_progress = ("t1", "in_progress", EVENING_UTC, "sync", "Saved addresses", None)
    cap = _tokyo_flow(monkeypatch, [], [1], [], [in_progress], [], now=now)

    flow = await DashboardService(cap).flow_metrics(days=30)

    in_progress_on = {c.date: c.in_progress for c in flow.cfd}
    assert (flow.cfd[0].date, flow.cfd[-1].date) == (date(2030, 12, 12), date(2031, 1, 11))
    assert (in_progress_on[date(2031, 1, 4)], in_progress_on[date(2031, 1, 5)]) == (0, 1)


async def test_flow_history_starts_on_the_team_day(monkeypatch):
    cap = _tokyo_flow(monkeypatch, [EVENING_UTC], [1], [], [], [])

    flow = await DashboardService(cap).flow_metrics(days=30)

    assert flow.history_starts == date(2031, 1, 5)


async def test_roadmap_today_is_the_team_day():
    cap = _Cap([])

    resp = await DashboardService(cap).roadmap()

    assert (resp.items, resp.today) == ([], TEAM_DAY)


# --- confidence windows --------------------------------------------------------


async def test_sprint_trend_window_opens_on_the_team_day():
    cap = _Cap([])

    assert await ConfidenceService(cap).get_sprint_trend("s1") == []

    assert "confidence_snapshots.snapshot_date >= '2030-12-27'" in _sql(cap.statements[0])


async def test_stream_direction_window_opens_on_the_team_day():
    cap = _Cap([])

    assert await ConfidenceService(cap)._stream_direction(["s1"]) == "steady"

    assert "confidence_snapshots.snapshot_date >= '2030-12-27'" in _sql(cap.statements[0])


async def test_portfolio_trend_window_opens_on_the_team_day(monkeypatch):
    monkeypatch.setattr(ConfidenceService, "_active_sprint_ids",
                        AsyncMock(return_value=["s1"]))
    cap = _Cap([])

    assert await ConfidenceService(cap).get_portfolio_trend() == []

    assert "confidence_snapshots.snapshot_date >= '2030-12-27'" in _sql(cap.statements[0])


# --- the analyses' "as of" day ------------------------------------------------


class _Stop(Exception):
    """Raised by a recorder so an analysis stops at the line under test."""


def _tokyo_as_of(monkeypatch, *answers):
    """A Tokyo clock with the data as of EVENING_UTC (the 5th there, the 4th in
    UTC), then the session's answers. `_data_as_of` clamps a future change to
    the wall clock, so it is replaced rather than fed."""
    monkeypatch.setattr(settings, "beat_timezone", "Asia/Tokyo")
    monkeypatch.setattr(AgentAnalysisService, "_data_as_of", AsyncMock(return_value=EVENING_UTC))
    return _Cap(*answers)


def _recording_current_sprint(monkeypatch):
    seen = []

    def record(sprints, today):
        seen.append(today)
        raise _Stop

    monkeypatch.setattr(AgentAnalysisService, "_current_sprint", staticmethod(record))
    return seen


async def test_blockers_pick_the_current_sprint_on_the_team_day(monkeypatch):
    seen = _recording_current_sprint(monkeypatch)

    with pytest.raises(_Stop):
        await AgentAnalysisService(_tokyo_as_of(monkeypatch, [], [])).detect_blockers_data()

    assert seen == [date(2031, 1, 5)]


async def test_sprint_plan_judges_the_boundaries_on_the_team_day(monkeypatch):
    seen = _recording_current_sprint(monkeypatch)

    with pytest.raises(_Stop):
        await AgentAnalysisService(_tokyo_as_of(monkeypatch, [], [])).plan_sprint()

    assert seen == [date(2031, 1, 5)]


def _release_ai(monkeypatch):
    ai = AsyncMock(return_value=({}, None))
    monkeypatch.setattr(AgentAnalysisService, "_ai", ai)
    monkeypatch.setattr(AgentAnalysisService, "_save", AsyncMock(return_value="p1"))
    return ai


async def test_a_sprint_starting_on_the_team_day_can_be_assessed(monkeypatch):
    _release_ai(monkeypatch)
    sprint = SimpleNamespace(
        id="s1", name="Loyalty Sprint 2403", start_date=date(2031, 1, 5), end_date=date(2031, 1, 19)
    )

    out = await AgentAnalysisService(_tokyo_as_of(monkeypatch, [], [sprint], [])).assess_release()

    assert out["report"]["version"] == "Loyalty Sprint 2403"


async def test_release_days_left_counts_from_the_team_day(monkeypatch):
    ai = _release_ai(monkeypatch)
    sprint = SimpleNamespace(
        id="s1", name="Loyalty Sprint 2403", start_date=date(2031, 1, 1), end_date=date(2031, 1, 8)
    )

    await AgentAnalysisService(_tokyo_as_of(monkeypatch, [], [sprint], [])).assess_release()

    # The 5th to the 8th in Tokyo; the UTC clock would say the 4th, so 4.
    assert '"daysLeft": 3' in ai.call_args.args[0]


# --- workforce ----------------------------------------------------------------


async def test_runs_today_counts_from_the_teams_midnight(monkeypatch):
    monkeypatch.setattr(settings, "beat_timezone", "Asia/Tokyo")
    monkeypatch.setattr(WorkforceStatsService, "_avg_minutes_to_pr", AsyncMock(return_value=None))
    monkeypatch.setattr(WorkforceStatsService, "_hours_saved", AsyncMock(return_value=None))
    monkeypatch.setattr(WorkforceStatsService, "_share_of_done", AsyncMock(return_value={}))
    cap = _Cap([], [0], [0], [0])

    await WorkforceStatsService(cap).get_stats()

    midnight = "agent_runs.created_at >= '2031-01-10 00:00:00+09:00'"
    assert [midnight in _sql(s) for s in cap.statements] == [False, False, True, True]
