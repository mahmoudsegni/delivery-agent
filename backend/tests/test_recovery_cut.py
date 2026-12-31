"""Pure tests for the forecast-sized recovery cut (issue #209).

Same fakes as test_scope_cut: no network, no DB, no LLM — the draft is
deterministic (the forecast's numbers are the proposal) and the session replays
canned results in call order: get_sprint, the pending-cut lookup, the sprint's
items (newest first, as the query orders them). The beat wiring that calls it is
in test_sprint_risk.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest

from app.config import team_today
from app.models.proposal import Proposal
from app.models.task import Task
from app.services.proposal_executor import execute
from app.services.sprint_service import PendingScopeCutError, SprintService
from test_release_notes import SPRINT_ID, FakeDB, FakeResult, make_sprint

OVER = {"remaining": 40, "p50_days": 14, "unit": "pts"}  # 40 - 40 * 10 / 14 = 11.4 over


def active_sprint(days_left=10):
    sprint = make_sprint()
    sprint.status = "active"
    sprint.end_date = team_today() + timedelta(days=days_left)
    return sprint


def item(ext, title, status, points, priority="medium", wtype="User Story"):
    return Task(
        id=str(uuid4()),
        external_id=ext,
        title=title,
        status=status,
        priority=priority,
        story_points=points,
        work_item_type=wtype,
    )


def sprint_rows():
    """Newest first, as the service's query orders them."""
    return [
        item("4125", "In flight", "in_progress", 3, "low"),
        item("4124", "Polish empty states", "todo", 2, "low"),
        item("4123", "Export CSV", "todo", 8, "high"),
        item("4122", "Dark mode", "backlog", 5, "medium"),
        item("4121", "Feature container", "todo", 0, "low", "Feature"),
        item("4120", "Audit log", "todo", 3, "high"),
        item("4119", "Shipped", "done", 5, "critical"),
    ]


def cut_db(sprint=None, pending=(), rows=None):
    return FakeDB(
        [
            FakeResult(sprint if sprint is not None else active_sprint()),
            FakeResult(list(pending)),  # the pending-cut lookup
            FakeResult(sprint_rows() if rows is None else rows),
        ]
    )


async def test_the_cut_lists_not_started_items_lowest_priority_first_until_the_median_fits():
    db = cut_db()
    p = await SprintService(db).draft_recovery_cut(UUID(SPRINT_ID), OVER)
    assert (p.type, p.state, p.confidence, p.created_by_agent) == (
        "scope_cut",
        "pending_review",
        "medium",
        "risk-watch",
    )
    c = p.content
    assert {
        k: c[k] for k in ("sprint_id", "unit", "remaining", "p50_days", "days_left", "over")
    } == {
        "sprint_id": SPRINT_ID,
        "unit": "pts",
        "remaining": 40,
        "p50_days": 14,
        "days_left": 10,
        "over": 11.4,
    }
    assert c["defer"] == ["#4124", "#4122", "#4123"]  # 2 + 5 + 8 = 15 >= 11.4; the audit log stays
    assert [(i["item"], i["points"]) for i in c["items"]] == [
        ("#4124", 2),
        ("#4122", 5),
        ("#4123", 8),
        ("#4120", 3),
    ]
    assert c["markdown"] == (
        "## Recovery plan for Sprint 2403\n\n"
        "The forecast puts the median 14d out for 40 pts with 10d left — about 11.4 pts over. "
        "Defer the not-started items below, lowest priority first, to bring the median inside "
        "the window (15 pts).\n\n"
        "- **#4124** Polish empty states — 2 pts, todo → defer\n"
        "- **#4122** Dark mode — 5 pts, backlog → defer\n"
        "- **#4123** Export CSV — 8 pts, todo → defer\n"
        "- **#4120** Audit log — 3 pts, todo — keep\n"
    )
    assert p.reasoning == (
        "Median 14d vs 10d left — 3 not-started item(s) (15 pts) proposed to defer, "
        "lowest priority first."
    )
    assert len(db.added) == 1 and db.added[0] is p


async def test_a_sprint_without_points_counts_items_and_stops_exactly_at_the_overrun():
    # 9 - 9 * 4 / 6 = 3 items over: exactly three go, the fourth stays.
    rows = [item(str(n), f"Item {n}", "todo", None) for n in range(1, 6)]
    p = await SprintService(cut_db(active_sprint(4), rows=rows)).draft_recovery_cut(
        UUID(SPRINT_ID), {"remaining": 9, "p50_days": 6, "unit": "items"}
    )
    assert p.content["defer"] == ["#1", "#2", "#3"] and p.content["over"] == 3.0
    assert (
        "(3 items)" in p.content["markdown"]
        and "#4** Item 4 — 0 pts, todo — keep" in p.content["markdown"]
    )
    assert p.reasoning.endswith("(3 items) proposed to defer, lowest priority first.")


@pytest.mark.parametrize(
    "forecast, rows, message",
    [
        ({"remaining": 40, "p50_days": 10, "unit": "pts"}, None, "10d median fits the 10d left"),
        (
            OVER,
            [item("1", "Busy", "in_progress", 3), item("2", "Shipped", "done", 2)],
            "no not-started item left to defer",
        ),
    ],
)
async def test_nothing_to_cut_is_refused_before_any_proposal(forecast, rows, message):
    db = cut_db(rows=rows)
    with pytest.raises(ValueError, match=message):
        await SprintService(db).draft_recovery_cut(UUID(SPRINT_ID), forecast)
    assert db.added == []


async def test_an_inactive_sprint_and_a_second_pending_cut_are_refused():
    planning = active_sprint()
    planning.status = "planning"
    with pytest.raises(ValueError, match="Recovery cuts apply to the active sprint"):
        # One canned result: a lookup after the guard would pop from an empty list.
        await SprintService(FakeDB([FakeResult(planning)])).draft_recovery_cut(
            UUID(SPRINT_ID), OVER
        )
    db = cut_db(active_sprint(), pending=[Proposal(content={"sprint_id": SPRINT_ID})])
    with pytest.raises(PendingScopeCutError, match="already pending review"):
        await SprintService(db).draft_recovery_cut(UUID(SPRINT_ID), OVER)
    assert db.added == []


async def test_approving_the_cut_produces_the_same_move_out_checklist_as_a_scope_cut():
    p = await SprintService(cut_db()).draft_recovery_cut(UUID(SPRINT_ID), OVER)
    p.state = "approved"  # what /approve does
    await execute(p, "mahmoud")
    assert p.execution_result["action"] == "apply_in_ado"
    assert p.execution_result["items"] == [
        {"item": "#4124", "title": "Polish empty states"},
        {"item": "#4122", "title": "Dark mode"},
        {"item": "#4123", "title": "Export CSV"},
    ]
