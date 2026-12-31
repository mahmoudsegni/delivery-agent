"""Pure tests for the scope-cut proposal (issue #92).

Mirrors test_retro_digest (whose fakes it reuses): no network, no DB, no LLM
(the draft is deterministic — the facts are the proposal), the session
replaying canned results in call order. The beat check follows test_sprint_risk.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.proposal import Proposal
from app.models.task import Task
from app.schemas.dashboard import InvestmentProfileResponse
from app.services.dashboard_service import DashboardService
from app.services.proposal_executor import execute
from app.services.sprint_service import SprintService
from app.tasks import sprint_tasks
from test_release_notes import SPRINT_ID, FakeDB, FakeResult, make_sprint, override
from test_sprint_risk import FakeResult as ScalarResult, FakeSession

ADDED = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)


def added(ext, title, status, points, wtype="User Story"):
    return Task(
        id=str(uuid4()), external_id=ext, title=title, status=status,
        story_points=points, work_item_type=wtype, created_at=ADDED,
        external_created_at=ADDED,
    )


def scope_cut_db(pending=(), tasks=None):
    """Canned results in the order draft_scope_cut executes queries."""
    sprint = make_sprint()
    sprint.status = "active"
    tasks = tasks if tasks is not None else [
        added("4121", "Silent order notifications", "in_progress", 2),
        added("4120", "Dynamic order templates", "todo", 3),
    ]
    return FakeDB(
        [
            FakeResult(sprint),  # get_sprint
            FakeResult(list(pending)),  # existing scope_cut proposals
            FakeResult(tasks),  # items that arrived after start_date
        ]
    )


def investment(**kw):
    """``investment_profile`` patched on the class (the service imports it inside the method)."""
    profile = InvestmentProfileResponse(
        **{
            "rows": [], "sprint_id": SPRINT_ID, "sprint_name": "Sprint 2403",
            "total_points": 20.0, "unplanned_items": 2, "unplanned_points": 5.0,
            "unplanned_share": 25.0, **kw,
        }
    )

    async def _profile(self, sprint_id=None):
        return profile

    return _profile


async def _no_investment(self, sprint_id=None):
    raise AssertionError("investment_profile must not be reached on this path")


def post(db):
    app.dependency_overrides[get_db] = override(db)
    try:
        return TestClient(app).post(f"/api/v1/sprints/{SPRINT_ID}/scope-cut")
    finally:
        app.dependency_overrides.clear()


def test_post_creates_pending_scope_cut_with_defer_list(monkeypatch):
    monkeypatch.setattr(settings, "scope_creep_threshold", 20)
    monkeypatch.setattr(DashboardService, "investment_profile", investment())
    db = scope_cut_db()
    r = post(db)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["type"] == "scope_cut"
    assert body["state"] == "pending_review"
    assert body["created_by_agent"] == "scope-watch"
    content = body["content"]
    assert content["sprint_id"] == SPRINT_ID
    assert content["unplanned_share"] == 25.0
    assert content["defer"] == ["#4120"]  # started work is never proposed for the cut
    assert content["items"][0] == {
        "item": "#4121", "title": "Silent order notifications",
        "status": "in_progress", "points": 2, "added": "2026-11-10",
    }
    md = content["markdown"]
    assert md.startswith(
        "## Scope creep in Sprint 2403\n\n"
        "25% of the sprint's points arrived after it started (2 items)."
    )
    assert "- **#4120** Dynamic order templates — 3 pts, todo → defer" in md
    assert "- **#4121** Silent order notifications — 2 pts, in_progress — keep" in md
    assert len(db.added) == 1


def test_containers_are_skipped_and_local_items_use_their_id(monkeypatch):
    monkeypatch.setattr(settings, "scope_creep_threshold", 20)
    monkeypatch.setattr(DashboardService, "investment_profile", investment())
    local = added(None, "Fix the loyalty export", "backlog", 1)
    epic = added("4130", "Storefront hardening", "todo", 8, wtype="Epic")
    r = post(scope_cut_db(tasks=[local, epic]))
    assert r.status_code == 201, r.text
    content = r.json()["content"]
    assert content["defer"] == [f"#{local.id[:8]}"]
    assert "#4130" not in content["markdown"]


def test_below_threshold_is_400(monkeypatch):
    monkeypatch.setattr(settings, "scope_creep_threshold", 20)
    monkeypatch.setattr(DashboardService, "investment_profile", investment(unplanned_share=19.9))
    db = scope_cut_db()
    r = post(db)
    assert r.status_code == 400
    assert "19.9% is below the 20% threshold" in r.json()["detail"]
    assert not db.added


def test_inactive_sprint_is_400(monkeypatch):
    monkeypatch.setattr(DashboardService, "investment_profile", _no_investment)
    r = post(FakeDB([FakeResult(make_sprint())]))  # status="completed"
    assert r.status_code == 400
    assert "active sprint" in r.json()["detail"]


def test_second_draft_is_409(monkeypatch):
    monkeypatch.setattr(DashboardService, "investment_profile", _no_investment)
    existing = Proposal(type="scope_cut", state="pending_review", content={"sprint_id": SPRINT_ID})
    db = scope_cut_db(pending=[existing])
    r = post(db)
    assert r.status_code == 409
    assert "pending review" in r.json()["detail"]
    assert not db.added


def test_unknown_sprint_is_404():
    assert post(FakeDB([FakeResult(None)])).status_code == 404


def cut_proposal():
    return Proposal(
        type="scope_cut",
        state="approved",
        content={
            "sprint_id": SPRINT_ID,
            "items": [
                {"item": "#4120", "title": "Dynamic order templates", "status": "todo", "points": 3},
                {"item": "#4121", "title": "Silent order notifications", "status": "in_progress", "points": 2},
            ],
            "defer": ["#4120"],
        },
    )


async def test_approve_produces_move_out_checklist():
    p = cut_proposal()
    await execute(p, "mahmoud")
    assert p.state == "approved"  # accepting the reduction is the act; the demo has no write side
    assert p.execution_result["action"] == "apply_in_ado"
    assert p.execution_result["targetSprint"] == SPRINT_ID
    assert p.execution_result["items"] == [{"item": "#4120", "title": "Dynamic order templates"}]
    assert "move these items out of the sprint" in p.execution_result["note"]


# --- beat check -----------------------------------------------------------------


class _Ctx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


def beat(monkeypatch, *, threshold, sprint, share=25.0, existing=False):
    """Patch everything check_scope_creep touches; returns (session, drafted)."""
    monkeypatch.setattr(settings, "scope_creep_threshold", threshold)
    session = FakeSession([ScalarResult(scalar=sprint)])  # get_active_sprint
    monkeypatch.setattr(sprint_tasks, "create_task_session", lambda: _Ctx(session))
    monkeypatch.setattr(DashboardService, "investment_profile", investment(unplanned_share=share))
    drafted = []

    async def has_scope_cut(self, sprint_id):
        return existing

    async def draft_scope_cut(self, sprint_id):
        drafted.append(sprint_id)
        return SimpleNamespace(id="p1")

    monkeypatch.setattr(SprintService, "has_scope_cut", has_scope_cut)
    monkeypatch.setattr(SprintService, "draft_scope_cut", draft_scope_cut)
    return session, drafted


async def test_threshold_zero_skips_entirely(monkeypatch):
    def _no_session():
        raise AssertionError("a disabled check must not open a session")

    monkeypatch.setattr(settings, "scope_creep_threshold", 0)
    monkeypatch.setattr(sprint_tasks, "create_task_session", _no_session)
    assert await sprint_tasks.check_scope_creep() == {"skipped": "disabled"}


async def test_no_active_sprint_skips(monkeypatch):
    _, drafted = beat(monkeypatch, threshold=20, sprint=None)
    assert await sprint_tasks.check_scope_creep() == {"skipped": "no_active_sprint"}
    assert not drafted


async def test_below_threshold_is_ok(monkeypatch):
    _, drafted = beat(monkeypatch, threshold=20, sprint=make_sprint(), share=19.9)
    assert await sprint_tasks.check_scope_creep() == {"status": "ok", "unplanned_share": 19.9}
    assert not drafted


async def test_existing_proposal_dedupes(monkeypatch):
    _, drafted = beat(monkeypatch, threshold=20, sprint=make_sprint(), existing=True)
    assert await sprint_tasks.check_scope_creep() == {"status": "over", "alerted": False}
    assert not drafted


async def test_over_threshold_drafts_and_commits_once(monkeypatch):
    sprint = make_sprint()
    session, drafted = beat(monkeypatch, threshold=20, sprint=sprint)
    assert await sprint_tasks.check_scope_creep() == {
        "status": "over", "alerted": True, "proposal_id": "p1", "unplanned_share": 25.0,
    }
    assert drafted == [sprint.id]
    assert session.commits == 1
