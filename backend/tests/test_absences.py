"""Pure proration tests for absence-based capacity.

No network, no DB — the math here is what ``team_load``, the board rail and
the agent's sprint-draft capacity rows consume; the SQL around it follows the
one-query patterns already covered elsewhere.
"""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.agents.tools import DatabaseTools
from app.config import settings
from app.database import get_db
from app.main import app
from app.schemas.team import AbsenceCreate, TeamAbsenceCreate
from app.services.team_service import (
    WORKDAY_HOURS,
    TeamService,
    absent_workdays,
    count_workdays,
    effective_capacity_hours,
)


class FakeAbsence:
    def __init__(self, starts_on: date, ends_on: date, member_id=None) -> None:
        self.starts_on = starts_on
        self.ends_on = ends_on
        self.member_id = member_id


class FakeMember:
    def __init__(
        self, capacity_hours_per_sprint: int = 60, *, id=None, name=None, email=None, role=None
    ) -> None:
        self.capacity_hours_per_sprint = capacity_hours_per_sprint
        self.id, self.name, self.email, self.role = id, name, email, role


class FakeSprint:
    capacity_breakdown: dict | None = None
    capacity_hours: int = 0

    def __init__(self, start_date: date, end_date: date) -> None:
        self.start_date = start_date
        self.end_date = end_date


# A standard two-week sprint: Mon 2026-11-02 → Fri 2026-11-13 (10 workdays).
SPRINT = FakeSprint(date(2026, 11, 2), date(2026, 11, 13))


def test_absence_straddling_boundary_counts_only_overlap():
    # Week before the sprint through Wed of its first week → Mon–Wed = 3 days.
    a = FakeAbsence(date(2026, 10, 26), date(2026, 11, 4))
    assert absent_workdays([a], SPRINT.start_date, SPRINT.end_date) == 3


def test_weekends_excluded():
    # Two full calendar weeks clipped to the sprint = 10 Mon–Fri days.
    a = FakeAbsence(date(2026, 11, 2), date(2026, 11, 15))
    assert absent_workdays([a], SPRINT.start_date, SPRINT.end_date) == 10


def test_absence_outside_sprint_counts_zero():
    a = FakeAbsence(date(2026, 10, 5), date(2026, 10, 9))
    assert absent_workdays([a], SPRINT.start_date, SPRINT.end_date) == 0
    assert effective_capacity_hours(FakeMember(), SPRINT, [a]) == 60


def test_count_workdays_is_inclusive_and_skips_weekends():
    mon, fri = date(2026, 11, 16), date(2026, 11, 20)
    assert count_workdays(mon, fri) == 5
    assert count_workdays(mon, mon) == 1
    assert count_workdays(date(2026, 11, 21), date(2026, 11, 22)) == 0


def test_capacity_clamps_at_zero_when_away_whole_sprint():
    a = FakeAbsence(date(2026, 11, 2), date(2026, 11, 13))
    assert effective_capacity_hours(FakeMember(), SPRINT, [a]) == 0


def test_no_absence_keeps_full_capacity():
    assert effective_capacity_hours(FakeMember(), SPRINT, []) == 60


def test_proration_flips_a_row_over_allocated():
    # 45h assigned is fine against 60h, over capacity once 2 workdays off.
    a = FakeAbsence(date(2026, 11, 2), date(2026, 11, 3))
    cap = effective_capacity_hours(FakeMember(), SPRINT, [a])
    assert cap == 60 - 2 * WORKDAY_HOURS
    assert 45 > cap  # team_load bar turns red / agent flags overload


def test_multiple_absences_sum():
    a1 = FakeAbsence(date(2026, 11, 2), date(2026, 11, 3))
    a2 = FakeAbsence(date(2026, 11, 12), date(2026, 11, 13))
    assert absent_workdays([a1, a2], SPRINT.start_date, SPRINT.end_date) == 4


def test_overlapping_entries_count_a_day_once():
    # "Vacation 2-6 Nov" plus "Day off 4 Nov" is five workdays, not six.
    week = FakeAbsence(date(2026, 11, 2), date(2026, 11, 6))
    day = FakeAbsence(date(2026, 11, 4), date(2026, 11, 4))
    assert absent_workdays([week, day], SPRINT.start_date, SPRINT.end_date) == 5
    assert effective_capacity_hours(FakeMember(), SPRINT, [week, day]) == 60 - 5 * WORKDAY_HOURS


def test_touching_ranges_are_one_stretch():
    a1 = FakeAbsence(date(2026, 11, 2), date(2026, 11, 4))
    a2 = FakeAbsence(date(2026, 11, 4), date(2026, 11, 6))
    assert absent_workdays([a1, a2], SPRINT.start_date, SPRINT.end_date) == 5


def test_duplicate_entry_is_not_two():
    a = FakeAbsence(date(2026, 11, 2), date(2026, 11, 3))
    assert absent_workdays([a, a], SPRINT.start_date, SPRINT.end_date) == 2


def test_overlapping_entries_outside_sprint_count_zero():
    a1 = FakeAbsence(date(2026, 10, 19), date(2026, 10, 23))
    a2 = FakeAbsence(date(2026, 10, 21), date(2026, 10, 21))
    assert absent_workdays([a1, a2], SPRINT.start_date, SPRINT.end_date) == 0


def test_no_sprint_means_no_proration():
    a = FakeAbsence(date(2026, 11, 2), date(2026, 11, 13))
    assert effective_capacity_hours(FakeMember(), None, [a]) == 60


def test_absence_create_rejects_reversed_dates():
    with pytest.raises(ValueError):
        AbsenceCreate(starts_on=date(2026, 11, 10), ends_on=date(2026, 11, 2))


# --- the agent's capacity read (DatabaseTools.get_team_capacity) ---------------

def _session(*results):
    """AsyncSession stand-in: each ``execute`` pops the next canned row list."""
    rows = iter(results)

    async def execute(stmt):
        canned = next(rows)
        return SimpleNamespace(
            scalar_one_or_none=lambda: canned[0] if canned else None,
            scalars=lambda: SimpleNamespace(all=lambda: canned),
        )

    return SimpleNamespace(execute=execute)


async def test_agent_team_capacity_prorates_like_the_board():
    # The brief's / deep agent's capacity read applies the same deduction as
    # team_load (#137's named cut): Alice is out Mon–Fri of week one → 60 - 5*8.
    alice, bob = FakeMember(id="alice"), FakeMember(id="bob")
    away = FakeAbsence(date(2026, 11, 2), date(2026, 11, 6), member_id="alice")

    async def run(sprint_id):
        # sprint → absences → members, in the order get_team_capacity asks.
        out = await DatabaseTools(_session([SPRINT], [away], [alice, bob])).get_team_capacity(
            sprint_id
        )
        return [m["available_hours"] for m in out["team_members"]], out["total_capacity_hours"]

    assert await run(None) == ([20, 60], 80)  # active sprint
    assert await run("sprint-1") == ([20, 60], 80)  # explicit id


async def test_agent_team_capacity_without_a_sprint_is_unprorated():
    # No active sprint → no window → raw hours, exactly as before.
    alice = FakeMember(id="alice")
    out = await DatabaseTools(_session([], [alice])).get_team_capacity()
    assert out["team_members"] == [
        {"id": "alice", "name": None, "email": None, "role": None, "available_hours": 60}
    ]
    assert out["total_capacity_hours"] == 60


async def test_agent_team_capacity_keeps_a_sprint_breakdown_for_the_total():
    # A sprint that carries its own breakdown still decides the total.
    planned = FakeSprint(SPRINT.start_date, SPRINT.end_date)
    planned.capacity_breakdown, planned.capacity_hours = {"alice": 15}, 15
    out = await DatabaseTools(_session([planned], [], [FakeMember(id="alice")])).get_team_capacity()
    assert out["total_capacity_hours"] == 15
    assert out["capacity_breakdown"] == {"alice": 15}


# --- team time off (#139): a public holiday is N rows, entered once -------------

HOLIDAY = {"starts_on": "2026-12-25", "ends_on": "2026-12-25", "note": "Christmas"}


def _team_db(found_ids, added):
    """Session stand-in for ``create_team_absence``: answers the id query (ids as the str
    column returns them), records ``add_all`` rows and stamps ``id`` / ``created_at`` on
    them at ``flush`` as the INSERT would. The query is left on ``db.stmt``."""
    stmts: list = []

    async def execute(stmt):
        stmts.append(stmt)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: found_ids))

    async def flush():
        for row in added:
            row.id, row.created_at = uuid4(), datetime(2026, 12, 16, tzinfo=UTC)

    return SimpleNamespace(execute=execute, add_all=added.extend, flush=flush, stmts=stmts)


async def test_team_absence_without_ids_covers_every_available_member():
    added = []
    db = _team_db(["a", "b", "c"], added)
    rows = await TeamService(db).create_team_absence(TeamAbsenceCreate.model_validate(HOLIDAY))
    assert rows == added and [r.member_id for r in rows] == ["a", "b", "c"]
    assert all(r.starts_on == date(2026, 12, 25) and r.note == "Christmas" for r in rows)
    assert "is_available" in str(db.stmts[0])  # unavailable members are left out


async def test_team_absence_with_ids_inserts_only_those_and_404s_on_an_unknown_one():
    member, ghost = uuid4(), uuid4()
    added = []
    db = _team_db([str(member)], added)  # the column hands ids back as str
    rows = await TeamService(db).create_team_absence(
        TeamAbsenceCreate.model_validate({**HOLIDAY, "member_ids": [member]})
    )
    assert [r.member_id for r in rows] == [member]
    db = _team_db([str(member)], added := [])
    with pytest.raises(HTTPException) as exc:
        await TeamService(db).create_team_absence(
            TeamAbsenceCreate.model_validate({**HOLIDAY, "member_ids": [member, ghost]})
        )
    assert exc.value.status_code == 404 and added == []


def test_team_absence_inherits_the_reversed_date_rule():
    with pytest.raises(ValueError):
        TeamAbsenceCreate(starts_on=date(2026, 12, 26), ends_on=date(2026, 12, 25))


def _post(body):
    """POST /api/v1/team/absences through the real middleware stack."""
    return TestClient(app).post("/api/v1/team/absences", json=body)


def test_team_absence_route_answers_201_with_one_row_per_member():
    ids = [str(uuid4()) for _ in range(3)]
    app.dependency_overrides[get_db] = lambda: _team_db(ids, [])
    try:
        res = _post(HOLIDAY)
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 201
    assert [(a["member_id"], a["note"]) for a in res.json()["absences"]] == [(i, "Christmas") for i in ids]


def test_team_absence_route_404s_on_an_unknown_member_and_adds_nothing():
    added = []
    app.dependency_overrides[get_db] = lambda: _team_db([], added)
    try:
        res = _post({**HOLIDAY, "member_ids": [str(uuid4())]})
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 404 and added == []


def test_team_absence_route_refuses_reversed_dates_and_sits_behind_the_passcode():
    app.dependency_overrides[get_db] = lambda: _team_db([], [])
    try:
        assert _post({"starts_on": "2026-12-26", "ends_on": "2026-12-25"}).status_code == 422
        settings.passcode = "sesame"
        assert _post(HOLIDAY).status_code == 401
    finally:
        settings.passcode = ""
        app.dependency_overrides.clear()
