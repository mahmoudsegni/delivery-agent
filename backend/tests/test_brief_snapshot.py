"""Pure tests for the brief snapshot's scope-creep block (issue #93) and
decided-last-day block (issue #100).

No network, no DB: ``DashboardService.investment_profile`` is stubbed, and so
are the rest of ``assemble_snapshot``'s collaborators.
"""

from datetime import date, datetime, timedelta, timezone

from app.agents.tools import DatabaseTools
from app.models.proposal import Proposal
from app.schemas.dashboard import InvestmentProfileResponse
from app.services.brief_service import BriefService
from app.services.confidence_service import ConfidenceService
from app.services.dashboard_service import DashboardService
from app.services.stream_service import StreamService
from app.services.workforce_stats_service import WorkforceStatsService
from test_release_notes import FakeDB, FakeResult


def _profile(**kw) -> InvestmentProfileResponse:
    empty = dict(rows=[], sprint_id=None, sprint_name=None, total_points=0.0)
    return InvestmentProfileResponse(**{**empty, **kw})


async def test_scope_creep_carries_the_active_sprints_unplanned_share(monkeypatch):
    async def investment_profile(self, sprint_id=None):
        return _profile(
            sprint_id="s1",
            sprint_name="Sprint 2405",
            total_points=130.0,
            unplanned_items=3,
            unplanned_points=28.0,
            unplanned_share=21.5,
        )

    monkeypatch.setattr(DashboardService, "investment_profile", investment_profile)
    out = await BriefService(FakeDB([]))._scope_creep()
    assert out == {"sprint": "Sprint 2405", "unplanned_items": 3, "unplanned_share": 21.5}


async def test_scope_creep_without_an_active_sprint_has_no_share(monkeypatch):
    async def investment_profile(self, sprint_id=None):
        return _profile()

    monkeypatch.setattr(DashboardService, "investment_profile", investment_profile)
    assert await BriefService(FakeDB([]))._scope_creep() == {
        "sprint": None,
        "unplanned_items": 0,
        "unplanned_share": None,
    }


async def test_assemble_snapshot_carries_scope_creep(monkeypatch):
    async def nothing(self, *args, **kwargs):
        return None

    async def no_streams(self):
        return []

    async def investment_profile(self, sprint_id=None):
        return _profile(unplanned_share=21.5)

    monkeypatch.setattr(StreamService, "list_streams", no_streams)
    monkeypatch.setattr(DashboardService, "investment_profile", investment_profile)
    for owner, name in [
        (ConfidenceService, "get_portfolio_confidence"),
        (ConfidenceService, "get_portfolio_trend"),
        (DatabaseTools, "get_sprint_status"),
        (DatabaseTools, "get_completed_tasks"),
        (WorkforceStatsService, "get_stats"),
        (BriefService, "_latest_standup_summary"),
        (BriefService, "_pending_proposal_counts"),
        (BriefService, "_decided_last_day"),
    ]:
        monkeypatch.setattr(owner, name, nothing)

    snapshot = await BriefService(FakeDB([])).assemble_snapshot()
    assert snapshot["scope_creep"] == {"sprint": None, "unplanned_items": 0, "unplanned_share": 21.5}


def _decided_proposal(**kw) -> Proposal:
    return Proposal(
        **{
            "type": "scope_cut",
            "state": "approved",
            "reviewed_at": datetime.now(timezone.utc) - timedelta(hours=2),
            "reviewed_by": "mahmoud",
            "reasoning": "Scope creep in Sprint 2403 is at 21%.\nCut the loyalty batch.",
            **kw,
        }
    )


async def test_decided_last_day_lists_what_was_decided_and_by_whom():
    rows = [
        _decided_proposal(),
        _decided_proposal(state="rejected", type="task_assignment", reviewed_by=None, reasoning=None),
    ]
    db = FakeDB([FakeResult(rows)])
    out = await BriefService(db)._decided_last_day()
    assert [d["decision"] for d in out] == ["approved", "rejected"]
    assert out[0] == {
        "decision": "approved",
        "type": "scope_cut",
        "by": "mahmoud",
        "summary": "Scope creep in Sprint 2403 is at 21%.",
    }
    assert out[1]["by"] is None and out[1]["summary"] == "Task assignment"  # no reasoning → type
    assert db._results == []  # exactly one query


def test_prompt_asks_for_the_decided_section():
    prompt = BriefService._build_prompt(date(2026, 12, 6), {"decided_last_day": []})
    assert '"decided": [' in prompt
    assert "decided_last_day" in prompt
